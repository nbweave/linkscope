#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Bounded public-page fetcher for content-evidence extraction.

Designed for explicit offline/loopback verification and bounded live runs.
The CLI here only prints a fetch plan; actual execution requires an explicit
run authorization and network policy.

Rules, each enforced in code:
* Every URL passes content_evidence.target_safety first and is requested in
  its exact_key form (a standards-equivalent percent-encoding). Nothing else
  is rewritten.
* Every hop resolves its host and is refused if any resolved address fails
  the address policy. The default policy admits global addresses only and
  refuses NAT64 addresses as well. The connection goes to the first pinned address,
  sending the original Host and TLS SNI, with certificate verification.
* robots.txt is read once per origin (scheme, host, port) before any page on
  that origin and matched by RFC 9309 rules (longest match, Allow wins a tie,
  * and $ patterns). As RFC 9309 §2.3.1.2 asks, up to five consecutive
  robots.txt redirects are followed, across hosts too, and the rules reached
  apply to the initial origin; every hop is an ordinary guarded request (URL
  rule, address check and pinning, pacing, budget, log). A location the
  fetcher does not request (a downgrade from https to http, an unsafe or
  incomparable location, a messaging host) makes the origin
  robots_redirect_unfollowable; a loop, a hop to a blocked host or a sixth
  redirect makes it unreachable. Neither is ever allowed. A 401, 403 or 429
  blocks the initial host; another 4xx allows everything; a 5xx, network or
  TLS failure makes the origin unreachable. Page redirects are unaffected.
* A page redirect is followed only to the same origin or as the https upgrade
  of an http origin on the default ports, and at most three hops.
* Every physical request is counted before it is sent, logged before it is
  sent and logged again when it ends, and a hard cap stops the run. There are
  no retries. Requests to one host are spaced by a minimum interval.
* Requests carry no cookies and no credentials, and send a fixed user agent.
* A watchdog closes the connection at the total time limit, whatever the
  server is doing (headers, handshake, body). A body is read up to a cap on
  its decompressed size, within a gap limit between reads. Only HTML is kept.
* A 401, 403 or 429 marks the host blocked. There is no login or CAPTCHA
  handling of any kind.
* Retention writes into a new output directory only: the request log, the
  raw HTML of kept pages with its sha256, and the sanitized evidence. A
  redirect location is never logged, only whether it passed the URL rule.
* Every record is fsynced, file and directory: log lines, kept pages, the
  manifest and the results. A log line or kept page that cannot be written
  stops the whole run (RecordWriteError), a log line before its request is
  sent and before the request is counted.

"""

from __future__ import annotations

import hashlib
import http.client
import os
import ipaddress
import json
import re
import socket
import ssl
import sys
import threading
import time
import zlib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence
from urllib.parse import urljoin, urlsplit

from linkscope.network_guard import NetworkGuardDenied
from linkscope.pagereads.evidence import categorize, exact_key, extract_link_evidence, target_safety

# 3: hypotheses read the plan's page type; rows state its provenance.
# 4: dns_unresolved is recorded apart from address_refused (which now always means a resolved
#    address the policy refused); a robots redirect to a location the fetcher does not request (the
#    URL rule, the messaging boundary, no exact form, a downgrade) is robots_redirect_unfollowable,
#    not robots_unreachable; messaging hosts are never requested. In version 3 and earlier, address_refused may also be a DNS failure.
FETCH_VERSION = 4
USER_AGENT = "LinkScopeFetcher/0.1"
ROBOTS_AGENT = "linkscopefetcher"
HTML_TYPES = frozenset({"text/html", "application/xhtml+xml"})
REDIRECTS = frozenset({301, 302, 303, 307, 308})
BLOCKING = frozenset({401, 403, 429})
_DEFAULT_PORT = {"http": 80, "https": 443}
# The default aggregate budget per page, which plans multiply by their pages. It is an
# authorized budget, not a bound: a run that needs more stops at its cap.
REQUESTS_PER_PAGE_MAX = 8
# The worst case one page can use under these limits, as an estimate only: two robots origins
# x (1 GET + 5 redirects) + the page (1 GET + 3 redirects). Plans record it next to their cap.
REQUESTS_PER_PAGE_WORST = 2 * (1 + 5) + (1 + 3)
_NAT64 = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("64:ff9b:1::/48"))
# An explicit scoped boundary, not a robots rule: messaging and contact endpoints are never requested,
# as a page, a robots file or any redirect hop, whatever a site points to. A host matches its domain
# and every subdomain.
MESSAGING_DOMAINS = frozenset({"wa.me", "whatsapp.com", "whatsapp.net", "t.me", "telegram.me", "m.me"})


def messaging_host(host: str | None) -> bool:
    name = (host or "").lower().rstrip(".")
    return any(name == domain or name.endswith("." + domain) for domain in MESSAGING_DOMAINS)


@dataclass(frozen=True)
class FetchLimits:
    max_requests: int
    connect_timeout_s: float = 10.0
    read_gap_s: float = 10.0
    total_s: float = 30.0
    max_body_bytes: int = 2_000_000
    max_robots_bytes: int = 512_000
    max_page_hops: int = 3
    max_robots_hops: int = 5
    per_host_interval_s: float = 5.0
    # DNS resolution runs outside total_s; this bounds it. A resolver still running at the bound is a
    # DNS failure (dns_unresolved, "timeout"); it never lets a request through unchecked.
    dns_timeout_s: float = 5.0


# deadline-clip v1: a timeout that ends within this of the binding deadline, on a request whose limits were lowered
# to it, is that deadline's cut: deadline_cut for the run's, total_timeout for the page's own allowance.
DEADLINE_TOLERANCE_S = 0.05


class BudgetExhausted(Exception):
    """The physical request cap is reached; the run stops."""


class SharedRequestBudget:
    """One request budget shared by several fetchers: the cap holds across workers, whatever order they ask in.
    (Verbatim from tools/known_source_read.py _SharedBudget at f3ec21b.)"""

    def __init__(self, cap: int) -> None:
        self.cap, self._used, self._lock = cap, 0, threading.Lock()
        self._numbered = 0  # request numbers stay unique when a request never sent is given back

    @property
    def used(self) -> int:
        with self._lock:
            return self._used

    def take(self) -> int:
        with self._lock:
            if self._used >= self.cap:
                raise BudgetExhausted
            self._used += 1
            self._numbered += 1
            return self._numbered

    def add(self, delta: int) -> None:
        with self._lock:
            self._used += delta


class SharedBudgetView:
    """A worker fetcher's budget: its own count over the shared one. The fetcher's `used -= 1` (a request never sent)
    is a read and a write, so the view turns the write into a delta on the shared total; one thread owns a view.
    (Verbatim from tools/known_source_read.py _BudgetView at f3ec21b.) Give a Fetcher a view, never the shared budget
    itself, whose `used` is read-only."""

    def __init__(self, shared: SharedRequestBudget) -> None:
        self.cap, self._shared, self._own = shared.cap, shared, 0

    @property
    def used(self) -> int:
        return self._own

    @used.setter
    def used(self, value: int) -> None:
        self._shared.add(value - self._own)
        self._own = value

    def take(self) -> int:
        number = self._shared.take()
        self._own += 1
        return number


class DeadlineReached(BudgetExhausted):
    """The caller's deadline (Fetcher.should_stop) passed before a request: nothing more is resolved or sent."""


EXCHANGE_METHODS = ("GET", "HEAD")
_ACCEPT = re.compile(r"[A-Za-z0-9*/+.,;=\- ]{1,120}")  # a media-range list, nothing that could split a header
_MEDIA_TYPE = re.compile(r"[a-z0-9!#$&^_.+-]{1,64}/[a-z0-9!#$&^_.+-]{1,64}")
# Response headers that change what a page runs or shows, and that Chromium enforces on a fulfilled
# answer: served on as sent, so a capture never runs, frames or keeps showing what a real browser
# would not (the site's CSP, type sniffing, framing, a header refresh that navigates away, a download,
# the features its Permissions-Policy denies to scripts).
# CORS, CORP and COEP are not in the list: Chromium does not enforce them on a fulfilled answer, so
# tools.content_capture checks them itself from allow_origin, resource_policy and embedder_policy.
POLICY_HEADERS = ("Content-Security-Policy", "X-Content-Type-Options", "X-Frame-Options", "Refresh",
                  "Content-Disposition", "Permissions-Policy")
_HEADER_VALUE = re.compile(r"[\x20-\x7e]{1,8192}")
_CHARSET = re.compile(r"[A-Za-z0-9._:-]{1,40}")


@dataclass(frozen=True)
class Exchange:
    """One pinned request's answer, for a caller that serves it on (tools.content_capture).

    outcome is "ok" (status and body are the answer's), "redirect" (location is the raw Location
    value, nothing followed), or any refusal or failure outcome of Fetcher._send, such as
    address_refused, dns_unresolved, messaging_host_refused, timeout, total_timeout, too_large,
    unsupported_encoding, decode_error, network_error, or url_refused. body is decoded: it never
    carries a Content-Encoding. set_cookie says the answer tried to set a cookie, which is never kept.
    """

    outcome: str
    status: int | None = None
    content_type: str = ""
    charset: str | None = None
    location: str | None = None
    body: bytes | None = None
    set_cookie: bool = False
    policy: tuple[tuple[str, str], ...] = ()  # POLICY_HEADERS as received, repeats joined
    allow_origin: str | None = None  # Access-Control-Allow-Origin as received
    resource_policy: str | None = None  # Cross-Origin-Resource-Policy as received
    embedder_policy: str | None = None  # Cross-Origin-Embedder-Policy as received

    @property
    def policy_intact(self) -> bool:
        """Every policy header can be served on exactly (plain printable text)."""
        return all(_HEADER_VALUE.fullmatch(value) for _name, value in self.policy)

    def headers(self) -> dict[str, str]:
        """What is served on: the media type and charset as parsed, each only when it is a plain token,
        and the POLICY_HEADERS as received. No Content-Encoding (the body is decoded), no
        Content-Length (the server's may describe the encoded body), no cookie."""
        served = {name: value for name, value in self.policy if _HEADER_VALUE.fullmatch(value)}
        if not _MEDIA_TYPE.fullmatch(self.content_type):
            return served  # no type, or not a type/subtype token: the browser decides, as with none
        charset = self.charset if self.charset and _CHARSET.fullmatch(self.charset) else None
        return {"Content-Type": self.content_type + (f"; charset={charset}" if charset else ""), **served}


class RecordWriteError(Exception):
    """A request log line or a kept page could not be written durably; the run stops."""


@dataclass
class _Budget:
    cap: int
    used: int = 0

    def take(self) -> int:
        if self.used >= self.cap:
            raise BudgetExhausted
        self.used += 1
        return self.used


def _global_only(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Global addresses only. On Python 3.13 is_global already judges an IPv4-mapped
    address by its IPv4 form and treats 6to4 and Teredo as non-global; NAT64 addresses,
    which it calls global, are refused because the IPv4 target behind them is unknown."""
    if isinstance(address, ipaddress.IPv6Address) and any(address in net for net in _NAT64):
        return False
    return address.is_global


def _system_resolver(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(info[4][0] for info in infos))


def _origin(url: str) -> tuple[str, str, int]:
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    return scheme, (parts.hostname or "").lower(), parts.port or _DEFAULT_PORT[scheme]


def _origin_text(origin: tuple[str, str, int]) -> str:
    scheme, host, port = origin
    shown = f"[{host}]" if ":" in host else host
    return f"{scheme}://{shown}" + ("" if port == _DEFAULT_PORT[scheme] else f":{port}")


def robots_redirect_refusal(source: str, location: str) -> str | None:
    """Why a robots redirect may not be followed, or None when it may.

    url_rule: the location fails the URL rule (a query, fragment or credentials); messaging_host:
    the explicit messaging boundary; uncomparable: no exact form; downgrade: https to http.
    Another host or port is otherwise allowed (RFC 9309 §2.3.1.2).
    """
    if target_safety(location) is not None:
        return "url_rule"
    following = exact_key(location)
    if following is None:
        return "uncomparable"
    if messaging_host(_origin(following)[1]):
        return "messaging_host"
    if _origin(source)[0] == "https" and _origin(following)[0] == "http":
        return "downgrade"
    return None


def robots_redirect(source: str, location: str) -> str | None:
    """The robots.txt URL a redirect leads to, or None when it may not be followed."""
    return None if robots_redirect_refusal(source, location) else exact_key(location)


def redirect_move(source: str, location: str) -> str | None:
    """None when the redirect may be followed, else the kind of move it makes."""
    old, new = _origin(source), _origin(location)
    if new == old:
        return None
    if old[1] != new[1]:
        return "other_host"
    if old[0] == "http" and new[0] == "https" and old[2] == 80 and new[2] == 443:
        return None
    if old[0] == "https" and new[0] == "http":
        return "scheme_downgrade"
    return "other_port"


def _bare(host: str) -> str:
    return host[4:] if host.startswith("www.") else host


def redirect_class(source: str, location: str) -> str:
    """What a redirect does, in words that hold no URL: same_origin, https_upgrade (the same host, http to https on
    the default ports), www_apex (only a leading "www." added or removed, same scheme and port), www_apex_https_upgrade
    (both), scheme_downgrade, other_port, or other_host (an unrelated host)."""
    old, new = _origin(source), _origin(location)
    if new == old:
        return "same_origin"
    upgrade = old[0] == "http" and new[0] == "https" and old[2] == 80 and new[2] == 443
    if old[1] == new[1]:
        if upgrade:
            return "https_upgrade"
        return "scheme_downgrade" if old[0] == "https" and new[0] == "http" else "other_port"
    if _bare(old[1]) == _bare(new[1]) and old[1] != new[1]:
        if (old[0], old[2]) == (new[0], new[2]):
            return "www_apex"
        if upgrade:
            return "www_apex_https_upgrade"
        return "scheme_downgrade" if old[0] == "https" and new[0] == "http" else "other_port"
    return "other_host"


CANONICAL_CLASSES = frozenset({"www_apex", "www_apex_https_upgrade"})


def _header_text(value: str) -> str:
    """http.client decodes header bytes as latin-1; recover UTF-8 when the bytes were UTF-8."""
    try:
        return value.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return value


# ---- robots.txt, RFC 9309 --------------------------------------------------

def _rule_pattern(value: str) -> str:
    """A rule path in the same percent-encoded form exact_key gives a request path."""
    key = exact_key("http://x" + (value if value.startswith("/") else "/" + value).replace("*", "%2A"))
    encoded = urlsplit(key).path if key else value
    query = urlsplit(key).query if key else ""
    return (encoded + ("?" + query if "?" in value else "")).replace("%2A", "*")


MAX_SITEMAP_LINES = 50


def robots_sitemap_lines(text: str, robots_url: str) -> list[str]:
    """The Sitemap: lines of a robots.txt (the key in any case), resolved against it, in order, at most
    MAX_SITEMAP_LINES. They are kept as read; a caller checks each like any other URL before requesting it."""
    found: list[str] = []
    for line in text.splitlines():
        key, _, value = line.partition(":")
        value = value.split(" #", 1)[0].strip()
        if key.strip().lower() == "sitemap" and value and len(value) <= 2048:
            absolute = urljoin(robots_url, value)
            if absolute not in found:
                found.append(absolute)
            if len(found) >= MAX_SITEMAP_LINES:
                break
    return found


def parse_robots(text: str) -> dict[str, list[tuple[bool, str]]]:
    """Groups by lower-case product token, each a list of (allow, pattern). Empty Disallow is dropped."""
    groups: dict[str, list[tuple[bool, str]]] = {}
    current: list[str] = []
    in_rules = False
    for raw in text.lstrip("\ufeff").splitlines():
        line = raw.split("#", 1)[0].strip()
        key, _, value = line.partition(":")
        key, value = key.strip().lower(), value.strip()
        if key == "user-agent":
            if in_rules:
                current, in_rules = [], False
            agent = value.split("/")[0].strip().lower()
            current.append(agent)
            groups.setdefault(agent, [])
        elif key in {"allow", "disallow"} and current:
            in_rules = True
            if value:
                for agent in current:
                    groups[agent].append((key == "allow", _rule_pattern(value)))
    return groups


def _glob_match(pattern: str, target: str) -> bool:
    """RFC 9309 path matching with * and a final $, without backtracking."""
    anchored = pattern.endswith("$")
    pieces = (pattern[:-1] if anchored else pattern).split("*")
    if not target.startswith(pieces[0]):
        return False
    if len(pieces) == 1:
        return target == pieces[0] if anchored else True
    position = len(pieces[0])
    for piece in pieces[1:-1]:
        found = target.find(piece, position)
        if found < 0:
            return False
        position = found + len(piece)
    last = pieces[-1]
    if anchored:
        return len(target) - len(last) >= position and target.endswith(last)
    return target.find(last, position) >= 0


def robots_allows(groups: Mapping[str, list[tuple[bool, str]]], url: str) -> bool:
    rules = groups.get(ROBOTS_AGENT)
    if rules is None:
        rules = groups.get("*", [])
    parts = urlsplit(url)
    target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    best: tuple[int, bool] | None = None
    for allow, pattern in rules:
        if _glob_match(pattern, target):
            rank = (len(pattern), allow)  # longest match wins; Allow wins a tie
            best = rank if best is None or rank > best else best
    return True if best is None else best[1]


# ---- connections -----------------------------------------------------------

class _PinnedHTTP(http.client.HTTPConnection):
    def __init__(self, host: str, port: int, pinned: str, limits: FetchLimits) -> None:
        super().__init__(host, port, timeout=limits.connect_timeout_s)
        self._pinned, self._gap = pinned, limits.read_gap_s
        self.raw: socket.socket | None = None
        self.fired = threading.Event()

    def connect(self) -> None:
        self.raw = socket.create_connection((self._pinned, self.port), self.timeout)
        self.raw.settimeout(self._gap)
        self.sock = self.raw
        if self.fired.is_set():
            raise TimeoutError("total limit")


class _PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int, pinned: str, limits: FetchLimits, context: ssl.SSLContext) -> None:
        super().__init__(host, port, timeout=limits.connect_timeout_s, context=context)
        self._pinned, self._gap, self._ctx = pinned, limits.read_gap_s, context
        self.raw: socket.socket | None = None
        self.fired = threading.Event()

    def connect(self) -> None:
        self.raw = socket.create_connection((self._pinned, self.port), self.timeout)
        self.raw.settimeout(self._gap)
        # Registered before the handshake, so the watchdog can shut the handshake down too.
        self.sock = self._ctx.wrap_socket(self.raw, server_hostname=self.host, do_handshake_on_connect=False)
        if self.fired.is_set():
            raise TimeoutError("total limit")
        self.sock.do_handshake()


def _abort(connection: Any) -> None:
    """Shut the connection's own descriptor. A TLS socket detaches the raw one it wraps,
    and SSLSocket.shutdown would clear its state, so the plain socket method is used."""
    connection.fired.set()
    for sock in (getattr(connection, "sock", None), getattr(connection, "raw", None)):
        if sock is not None:
            try:
                socket.socket.shutdown(sock, socket.SHUT_RDWR)
            except OSError:
                pass


# The outcomes of a sent request that are the server's own answer, the same on a repeat: shared by RobotsCache.
_SHAREABLE = frozenset({"ok", "redirect", "too_large", "decode_error", "unsupported_encoding"})


class ByteLedger:
    """A run's ceiling on the bodies read outside a page stream (robots.txt, error and non-HTML answers), shared by
    every fetcher of a run. Each such read reserves its whole bound (cap + 1, the byte that shows an overrun) before
    its first body byte and gives back what it did not use, so the body bytes received (after transfer decoding) and
    the bytes decompressed each stay within the total however the workers interleave. A read the ledger cannot cover
    in full is not made: body_budget_exhausted, nothing read. Streamed pages keep their own ceiling."""

    def __init__(self, total: int) -> None:
        if isinstance(total, bool) or not isinstance(total, int) or total < 0:
            raise ValueError("a byte ledger's total is a non-negative integer")
        self.total, self.left, self.charged, self.refused = total, total, 0, 0
        self._lock = threading.Lock()

    def reserve(self, wanted: int) -> bool:
        with self._lock:
            if wanted > self.left:
                self.refused += 1
                return False
            self.left -= wanted
            return True

    def settle(self, reserved: int, used: int) -> None:
        """Gives back what a read reserved and did not use; used never exceeds reserved."""
        used = min(used, reserved)
        with self._lock:
            self.left += reserved - used
            self.charged += used


class RobotsCache:
    """robots.txt answers shared by fetchers, keyed by the exact URL of each request and what was asked (kind and
    byte cap), with one flight per key: a URL that several origins' robots.txt redirect to is requested once, and
    every other asker waits for that one answer and reuses it. What is shared is each hop's answer (its record and
    body), never a verdict: each fetcher still follows its own chain and evaluates its own page against the rules it
    leads to, so an origin's robots scope, the redirect rules, the blocked hosts and the error meaning are all as
    without the cache. A reused answer takes no budget and no pacing, since nothing is sent. Entries live max_age_s.
    Share one cache only among fetchers made the same way (one factory: the same address policy, resolver, TLS
    context and user agent), since an answer is reused as the fetcher that sent it received it.
    """

    def __init__(self, max_age_s: float = 3600.0, clock: Callable[[], float] = time.monotonic) -> None:
        self.max_age_s, self.clock = max_age_s, clock
        self._guard = threading.Lock()
        self._entries: dict[tuple[str, str, int], dict[str, Any]] = {}
        self.fetches = 0  # physical robots requests made through the cache
        self.reuses = 0

    def answer(self, key: tuple[str, str, int], fetch: Callable[[], tuple[dict[str, Any], bytes | None]],
               wait_s: float | None = None) -> tuple[dict[str, Any] | None, bytes | None, bool]:
        """(record, body, reused) for key. fetch() runs once per live key while its answer is a whole HTTP answer
        (a status, and a body read to its end or refused for a fixed reason: _SHAREABLE). A failure with no such
        answer (a timeout, a network or DNS failure, a refusal that sent nothing, an exception) is never shared:
        the asker that met it keeps it, and the next asker fetches for itself. fetches counts only sent requests.
        wait_s (deadline-clip v1) bounds a waiter's whole wait, across flights: past it, (None, None, True)."""
        end = None if wait_s is None else time.monotonic() + wait_s  # one absolute end, never restarted on a loop
        while True:
            with self._guard:
                entry = self._entries.get(key)
                if entry is not None and "result" in entry and self.clock() - entry["at"] > self.max_age_s:
                    del self._entries[key]  # expired
                    entry = None
                owner = entry is None
                if owner:
                    entry = {"done": threading.Event(), "at": self.clock()}
                    self._entries[key] = entry
            if not owner:
                remaining = None if end is None else end - time.monotonic()
                if remaining is not None and (remaining <= 0 or not entry["done"].wait(remaining)):
                    return None, None, True  # the waiter's deadline came first; nothing was shared or sent
                if remaining is None:
                    entry["done"].wait()
                if "result" not in entry:
                    continue  # the owner got no answer to share: fetch for this asker
                with self._guard:
                    self.reuses += 1
                record, body = entry["result"]
                return dict(record), body, True
            try:
                record, body = fetch()
            except BaseException:
                with self._guard:
                    self._entries.pop(key, None)
                entry["done"].set()
                raise
            with self._guard:
                if record.get("n") is not None:
                    self.fetches += 1  # sent, so physical
                if record.get("status") is not None and record.get("outcome") in _SHAREABLE:
                    entry["result"] = (dict(record), body)
                else:
                    self._entries.pop(key, None)
            entry["done"].set()
            return dict(record), body, False


@dataclass
class Fetcher:
    """One bounded fetch session. Resolver, address policy, TLS context and clock are injectable for tests."""

    limits: FetchLimits
    resolver: Callable[[str, int], list[str]] = _system_resolver
    address_allowed: Callable[[Any], bool] = _global_only
    ssl_context: ssl.SSLContext | None = None
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    log_path: Path | None = None
    # A caller's deadline, checked before every physical request (robots, redirect hops and pages alike): when it
    # returns True, DeadlineReached is raised and nothing is resolved or sent. None, the default, never stops.
    should_stop: Callable[[], bool] | None = None
    # The rule the URL given to fetch_page must pass. target_safety by default, which refuses any query;
    # tools.public_query.reviewed_rule is the optional policy that admits a plain public query on an exact
    # acquisition url_from that is on a reviewed list and passes the format layer. Redirect targets and robots.txt keep target_safety: a query arriving by redirect is
    # never admitted, since it is not the acquisition's address and a short session id passes any format rule.
    page_url_rule: Callable[[str], str | None] = target_safety
    # robots.txt answers shared with fetchers made the same way (RobotsCache: one factory, the same address policy,
    # resolver and TLS context). None, the default, reads every robots.txt itself, as before.
    robots_cache: RobotsCache | None = None
    # Follow a page redirect that only adds or drops a leading "www." (with or without http to https on the default
    # ports). False, the default, follows none of them: such a move is recorded as other_host and not followed.
    # Every followed hop is checked again (the URL rule, DNS, the address policy, the origin's robots.txt, caps).
    canonical_redirects: bool = False
    # Add each redirect's URL-free class to fetch_page's outcome (redirect_class, redirect_classes). False, the
    # default, keeps the outcome as it was.
    record_redirects: bool = False
    # Opt-in (stream-packet v1): a factory
    # (response URL, Content-Type charset) -> sink with feed(bytes) -> bool and close(*, complete) -> dict. A page
    # answering 200 with an HTML type is then streamed into the sink, never accumulated, and fetch_page returns
    # "fetched" or "fetched_truncated" with the sink's result as "stream" and no "body". None keeps every outcome
    # and output as it was.
    page_stream: Callable[[str, str | None], Any] | None = None
    # Opt-in (deadline-clip v1): the seconds
    # left before the caller's run deadline. With it, fetch_page also sets one page deadline (its start plus total_s,
    # shared by every hop and never restarted), and every phase of every request (DNS, pacing, connect, read gap,
    # total) is bounded by the nearer of the two, recomputed then; no request is sent once either has passed. None
    # keeps every request, record and outcome as it was, with total_s per physical request.
    deadline_remaining: Callable[[], float] | None = None
    # Opt-in: one ByteLedger shared by a run's fetchers bounds every body read outside a page stream; each record of
    # such a read then also carries received_bytes. None, the default, keeps every read, record and outcome as it was.
    body_ledger: ByteLedger | None = None
    budget: _Budget = field(init=False)
    requests: list[dict[str, Any]] = field(default_factory=list)
    _robots: dict[tuple[str, str, int], Any] = field(default_factory=dict)
    _sitemaps: dict[tuple[str, str, int], list[str]] = field(default_factory=dict)
    _last_sent: dict[str, float] = field(default_factory=dict)
    _blocked: set[str] = field(default_factory=set)
    _page_deadline: float | None = field(default=None, init=False, repr=False)
    # Every resolver thread this fetcher started and that has not ended, and the first guard denial one of them
    # raised after its caller had timed out (see late_denial); both under _resolver_lock.
    _resolvers: set[threading.Thread] = field(default_factory=set, init=False, repr=False)
    _late_denial: NetworkGuardDenied | None = field(default=None, init=False, repr=False)
    _resolver_lock: Any = field(default_factory=threading.Lock, init=False, repr=False)

    def __post_init__(self) -> None:
        self.budget = _Budget(self.limits.max_requests)
        if self.ssl_context is None:
            self.ssl_context = ssl.create_default_context()

    def _log(self, record: Mapping[str, Any]) -> None:
        if self.log_path is None:
            return
        line = {k: v for k, v in record.items() if k != "location"}
        if "location" in record:
            line["location_reason"] = target_safety(record["location"]) or "passes the URL rule"
        try:
            created = not self.log_path.exists()
            with open(self.log_path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(line, ensure_ascii=False) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            if created:
                _fsync_dir(self.log_path.parent)
        except OSError as error:
            raise RecordWriteError("the request log could not be written") from error

    # -- one physical request ------------------------------------------------

    def _resolve(self, host: str, port: int, bound: float | None = None) -> tuple[list[str] | None, dict[str, Any]]:
        """The resolver's answer within dns_timeout_s (or a lower bound, the time left before a deadline), or None
        with what went wrong. The resolver runs in a thread this fetcher tracks until it ends (wait_resolvers); a
        guard denial it raises after this call timed out is kept for late_denial, never lost."""
        box: dict[str, Any] = {}
        worker = threading.Thread(target=lambda: self._resolve_into(box, host, port, worker), daemon=True)
        started = time.monotonic()
        with self._resolver_lock:
            self._resolvers.add(worker)
        try:
            worker.start()
        except BaseException:
            with self._resolver_lock:
                self._resolvers.discard(worker)
            raise
        worker.join(self.limits.dns_timeout_s if bound is None else bound)
        info: dict[str, Any] = {"resolve_ms": round((time.monotonic() - started) * 1000, 1)}
        with self._resolver_lock:  # the thread stores its result under the same lock: none slips between the two
            if "guard" in box:  # checked first: a denial stored as the join timed out is still the guard's
                raise box["guard"]
            box["abandoned"] = "done" not in box
        if box["abandoned"]:  # a denial that arrives later goes to late_denial
            return None, {**info, "dns_error": "timeout"}
        if "error" in box:
            return None, {**info, "dns_error": box["error"]}
        return box.get("answer"), info

    def _resolve_into(self, box: dict[str, Any], host: str, port: int, worker: Any) -> None:
        """A resolver thread's body: the answer or what went wrong into box, under _resolver_lock, and a guard denial
        that came after its caller timed out into _late_denial (the first one kept)."""
        result: dict[str, Any] = {}
        try:
            result["answer"] = list(self.resolver(host, port))
        except NetworkGuardDenied as error:  # a guard denial is carried to the caller, never a DNS failure
            result["guard"] = error
        except socket.gaierror as error:
            result["error"] = f"gai:{error.errno}"
        except OSError as error:
            result["error"] = type(error).__name__
        except Exception as error:  # noqa: BLE001 - an injected resolver's failure is a DNS failure
            result["error"] = type(error).__name__
        finally:
            with self._resolver_lock:
                box.update(result, done=True)
                if box.get("abandoned") and "guard" in result and self._late_denial is None:
                    self._late_denial = result["guard"]
                self._resolvers.discard(worker)

    def late_denial(self) -> NetworkGuardDenied | None:
        """The first guard denial a resolver thread raised after its caller had timed out (that fetch was then
        dns_unresolved by timeout); None when there was none. Wait with wait_resolvers first to see every one."""
        with self._resolver_lock:
            return self._late_denial

    def pending_resolvers(self) -> int:
        """How many of this fetcher's resolver threads are still running, counted under the resolver lock."""
        with self._resolver_lock:
            return len(self._resolvers)

    def wait_resolvers(self, timeout: float) -> bool:
        """Waits at most timeout seconds for this fetcher's resolver threads still running; True when none is left."""
        ends = time.monotonic() + max(0.0, timeout)
        while True:
            with self._resolver_lock:
                left = next(iter(self._resolvers), None)
            if left is None:
                return True
            remaining = ends - time.monotonic()
            if remaining <= 0:
                return False
            left.join(remaining)

    def _pin(self, host: str, port: int, bound: float | None = None) -> tuple[str | None, str | None, dict[str, Any]]:
        """(pinned address, refusal, info). The refusal is dns_unresolved when no address came back
        (an error, a timeout, an empty or unreadable answer) and address_refused when an address
        resolved but the policy refuses it; nothing is sent in either case."""
        answer, info = self._resolve(host, port, bound)
        if answer is None:
            return None, "dns_unresolved", info
        try:
            addresses = [ipaddress.ip_address(a.split("%")[0]) for a in answer]
        except ValueError:
            return None, "dns_unresolved", {**info, "dns_error": "unreadable_answer"}
        if not addresses:
            return None, "dns_unresolved", {**info, "dns_error": "no_address"}
        if not all(self.address_allowed(a) for a in addresses):
            return None, "address_refused", {**info, "address_check": "non_global"}
        return str(addresses[0]), None, info

    def _pace(self, host: str) -> str | None:
        """Wait out the per-host interval; with a deadline, a wait that would reach the binding deadline is not slept:
        the run's is DeadlineReached, the page's returns "pacing" (nothing is then sent)."""
        last = self._last_sent.get(host)
        if last is not None:
            wait = self.limits.per_host_interval_s - (self.clock() - last)
            if wait > 0:
                left = self._left()
                if left is not None and wait >= left[0]:
                    if left[1] == "run_deadline":
                        raise DeadlineReached
                    return "pacing"
                self.sleep(wait)
        return None

    def _read_body(self, response: http.client.HTTPResponse, cap: int, truncate: bool,
                   bounded: bool = False) -> tuple[bytes, str, int, int]:
        """(body, outcome, bytes received, bytes decompressed). At most cap + 1 bytes are decompressed: one byte past
        the cap is an overrun (too_large, or for a truncating read the part up to the cap, cut at its last line
        break). bounded (a ByteLedger is set) also takes at most cap + 1 bytes from http.client and treats more
        received than the cap as the same overrun; unbounded, the reads and outcomes are as they always were.
        should_stop() is asked before every read: once true, DeadlineReached and nothing more is read. A body whose
        framing ended early (a Content-Length not met, a gzip or deflate stream with no end) is truncated_body, empty;
        a chunked body with no terminating chunk is truncated_body too. The end of a gzip or deflate stream is not
        the end of the body: reading goes on to the transport end, and any byte after the stream is
        unsupported_coding, empty. Only a body of unknown length
        (no Content-Length, not chunked, identity) is whole at EOF."""
        encoding = (response.getheader("Content-Encoding") or "identity").strip().lower()
        if encoding not in {"identity", "gzip", "deflate"}:
            return b"", "unsupported_encoding", 0, 0
        inflater = None if encoding == "identity" else zlib.decompressobj(
            16 + zlib.MAX_WBITS if encoding == "gzip" else zlib.MAX_WBITS)
        body = bytearray()
        received = 0
        # the watchdog in _send bounds the total time; a compressed stream's end is not the body's end (12.2)
        while True:
            self._check_deadline()  # a stop is a cut before the next read, never a usable body
            try:
                chunk = response.read1(min(65536, cap + 1 - received) if bounded else 65536)
            except http.client.IncompleteRead:  # a chunked body cut before its terminating chunk
                return b"", "truncated_body", received, len(body)
            if not chunk:
                break
            received += len(chunk)
            if inflater is not None:
                chunk, failure = _inflate_step(inflater, chunk, cap + 1 - len(body))
                if failure:
                    return b"", failure, received, len(body)
            body += chunk
            if len(body) > cap or (bounded and received > cap):
                return (*_overrun(bytes(body), cap, truncate), received, len(body))
        if _cut_short(response, inflater):
            return b"", "truncated_body", received, len(body)
        return bytes(body), "ok", received, len(body)

    def _stream_body(self, response: http.client.HTTPResponse, cap: int, sink: Any) -> tuple[str, int, int]:
        """(outcome, bytes fed, bytes received): the body into sink, at most cap received and cap expanded bytes,
        inflating at most STREAM_STEP bytes per step. At most cap + 1 bytes are ever taken from http.client and at
        most cap + 1 inflated: the one byte past the cap is how an overrun is seen, and it is never fed or counted.
        "truncated" when a bound or the sink stopped it."""
        encoding = (response.getheader("Content-Encoding") or "identity").strip().lower()
        if encoding not in {"identity", "gzip", "deflate"}:
            return "unsupported_encoding", 0, 0
        inflater = None if encoding == "identity" else zlib.decompressobj(
            16 + zlib.MAX_WBITS if encoding == "gzip" else zlib.MAX_WBITS)
        fed = received = 0
        while inflater is None or not inflater.eof:  # the watchdog in _send bounds the total time
            chunk = response.read1(min(65536, cap + 1 - received))
            if not chunk:
                # http.client's read1 answers an early close with b"": a Content-Length still unmet, or a compressed
                # stream with no end, is a body cut short, never a whole one (so never "ok", never a negative)
                if response.length or (inflater is not None and not inflater.eof):
                    return "incomplete_body", fed, received
                break
            wire_over = received + len(chunk) > cap
            chunk = chunk[:cap - received]
            received += len(chunk)
            pieces = iter([chunk]) if inflater is None else _inflate(inflater, chunk, lambda: cap + 1 - fed)
            try:
                for piece in pieces:
                    part = piece[:cap - fed]
                    fed += len(part)
                    keep = sink.feed(part) if part else True  # fed first: the sink gets exactly up to the bound
                    if len(part) < len(piece) or not keep:
                        return "truncated", fed, received
            except zlib.error:
                return "decode_error", fed, received
            if wire_over:
                return "truncated", fed, received
        return "ok", fed, received

    def exchange(self, url: str, *, method: str = "GET", accept: str = "*/*", kind: str = "capture") -> Exchange:
        """One pinned request for a caller that serves the answer on.

        The same path as every fetcher request (_send): the messaging boundary, the DNS bound, the
        address policy checked on the address the connection then uses (Host and SNI keep the name,
        and the certificate is verified), the budget counted before the send, the journal, total_s,
        read_gap_s and max_body_bytes. Only GET and HEAD. The request headers are the fetcher's own:
        no cookie, no credentials and nothing forwarded from the caller, except an Accept value
        checked to be a plain media-range list. A redirect is returned, never followed. Raises
        BudgetExhausted like every request.
        """
        if method not in EXCHANGE_METHODS:
            raise ValueError(f"exchange serves only {EXCHANGE_METHODS}")
        if not _ACCEPT.fullmatch(accept):
            raise ValueError("the Accept value is not a plain media-range list")
        parts = urlsplit(url)
        if parts.scheme.lower() not in _DEFAULT_PORT or not parts.hostname or parts.username is not None \
                or parts.password is not None:
            return Exchange("url_refused")
        facts: dict[str, Any] = {}
        record, body = self._send(url, kind, self.limits.max_body_bytes, method=method, accept=accept, facts=facts)
        outcome = record["outcome"]
        return Exchange(outcome, status=record.get("status"), content_type=record.get("content_type", ""),
                        charset=record.get("charset"), location=record.get("location") if outcome == "redirect"
                        else None, body=body if outcome == "ok" else None,
                        set_cookie=bool(facts.get("set_cookie")), policy=tuple(facts.get("policy", ())),
                        allow_origin=facts.get("allow_origin"), resource_policy=facts.get("resource_policy"),
                        embedder_policy=facts.get("embedder_policy"))

    def _send(self, url: str, kind: str, cap: int, *, truncate: bool = False, method: str = "GET",
              accept: str = "text/html,application/xhtml+xml",
              facts: dict[str, Any] | None = None,
              stream: dict[str, Any] | None = None) -> tuple[dict[str, Any], bytes | None]:
        """One physical request; the record goes to the log, the body only to the caller. facts, when
        given, receives response facts that stay out of the journal (whether a cookie was offered). stream,
        when given, receives the page_stream sink's result ("result") for a 200 HTML answer, and "interrupted"
        when the transport failed mid-body; the body is then never returned or kept."""
        scheme, host, port = _origin(url)
        record: dict[str, Any] = {"n": None, "kind": kind, "origin": _origin_text((scheme, host, port))}
        body: bytes | None = None
        self._check_deadline()
        if messaging_host(host):
            record["outcome"] = "messaging_host_refused"  # the explicit boundary; nothing resolved or sent
            self.requests.append(record)
            self._log(record)
            return record, None
        left = self._left()
        if left is not None and left[0] <= 0:
            return self._page_expired(record, "dns")
        bound = None if left is None else min(self.limits.dns_timeout_s, left[0])
        pinned, refusal, info = self._pin(host, port, bound)
        if pinned is None:
            if bound is not None and bound < self.limits.dns_timeout_s - DEADLINE_TOLERANCE_S \
                    and info.get("dns_error") == "timeout":
                # a deadline's cut, never the resolver's failure: the run's is deadline_cut, the page's own
                # allowance total_timeout (so a robots lookup cut so is never kept as the origin's verdict)
                record.update(clipped_to_s=round(bound, 3), clip=left[1], cut_phase="dns")
                run = left[1] == "run_deadline"
                refusal = "deadline_cut" if run else "total_timeout"
                info = {**info, "dns_error": "deadline_cut" if run else "page_deadline"}
            record.update(outcome=refusal, **info)  # nothing was sent
            self.requests.append(record)
            self._log(record)
            return record, None
        if self._pace(host) == "pacing":
            return self._page_expired(record, "pacing")
        self._check_deadline()  # pacing may have slept past it
        limits, left = self._clipped_limits(record)
        if left is not None and left[0] <= 0:
            return self._page_expired(record, "send")
        record["n"] = self.budget.take()
        try:
            self._log({**record, "phase": "sending"})
        except RecordWriteError:
            self.budget.used -= 1  # never sent, so never counted
            raise
        if left is not None:  # the journal write took time: read both deadlines again just before the send
            record.pop("clipped_to_s", None)
            record.pop("clip", None)
            try:
                limits, left = self._clipped_limits(record)
            except DeadlineReached:
                left = (0.0, "run_deadline")
            if left[0] <= 0:
                self.budget.used -= 1  # never sent, so never counted
                record.update(n=None, outcome="deadline_cut" if left[1] == "run_deadline" else "total_timeout",
                              clip=left[1], cut_phase="send")
                self.requests.append(record)
                self._log({**record, "phase": "done"})
                return record, None
        parts = urlsplit(url)
        target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        connection = self._connection(record, scheme, host, port, pinned, limits)
        started = self.clock()
        self._last_sent[host] = started
        fired = connection.fired
        watchdog = threading.Timer(limits.total_s, _abort, args=(connection,))
        watchdog.daemon = True
        watchdog.start()
        try:
            connection.request(method, target, headers={
                "User-Agent": USER_AGENT, "Accept": accept,
                "Accept-Encoding": "gzip, deflate", "Connection": "close"})
            response = connection.getresponse()
            if facts is not None:
                facts["set_cookie"] = response.getheader("Set-Cookie") is not None
                facts["policy"] = [(name, ", ".join(values)) for name in POLICY_HEADERS
                                   if (values := response.headers.get_all(name))]
                facts["allow_origin"] = response.getheader("Access-Control-Allow-Origin")
                facts["resource_policy"] = response.getheader("Cross-Origin-Resource-Policy")
                facts["embedder_policy"] = response.getheader("Cross-Origin-Embedder-Policy")
            record["status"] = response.status
            record["content_type"] = (response.getheader("Content-Type") or "").split(";")[0].strip().lower()
            record["charset"] = _charset(response.getheader("Content-Type") or "")
            if response.status in REDIRECTS:
                record["location"] = _header_text(response.getheader("Location") or "")
                record["outcome"] = "redirect"
            elif stream is not None and response.status == 200 and record["content_type"] in HTML_TYPES \
                    and method == "GET":
                stream["sink"] = self.page_stream(url, record["charset"])
                outcome, fed, received = self._stream_body(response, cap, stream["sink"])
                record["outcome"], record["bytes"], record["received_bytes"] = outcome, fed, received
            elif self.body_ledger is not None and not self.body_ledger.reserve(cap + 1):
                record["outcome"], record["bytes"], record["received_bytes"] = "body_budget_exhausted", 0, 0
            else:  # http.client reads no body for a HEAD, so it comes back empty
                used = cap + 1  # a read that raised mid-body read an unknown amount: its whole reservation is charged
                try:
                    read, outcome, received, expanded = self._read_body(response, cap, truncate,
                                                                        bounded=self.body_ledger is not None)
                    used = max(received, expanded)
                finally:
                    if self.body_ledger is not None:
                        self.body_ledger.settle(cap + 1, used)
                record["outcome"], record["bytes"] = outcome, len(read)
                if self.body_ledger is not None:
                    record["received_bytes"] = received
                body = read if outcome == "ok" else None
        except NetworkGuardDenied:
            raise  # an offline guard's denial is never a recorded outcome
        except DeadlineReached:
            self._journal_cut(record, "body")  # sent and counted: it gets its end record, then the stop is raised
            raise
        except Exception as error:  # noqa: BLE001 - every failure is recorded by kind; the run goes on
            if fired.is_set():
                record["outcome"] = "total_timeout"
            elif isinstance(error, (socket.timeout, TimeoutError)):
                record["outcome"] = "timeout"
            elif isinstance(error, (OSError, http.client.HTTPException)):
                record["outcome"] = "network_error"
            else:
                record["outcome"], record["error_type"] = "client_error", type(error).__name__
        finally:
            watchdog.cancel()
            connection.close()
            record["elapsed_ms"] = round((self.clock() - started) * 1000, 1)
        if fired.is_set():  # whatever arrived before the abort is not trusted, the status included
            record["outcome"], body = "total_timeout", None
            record.pop("location", None)
            record.pop("status", None)
        if left is not None and "clipped_to_s" in record and record["outcome"] in ("timeout", "total_timeout") \
                and self.clock() - started >= left[0] - DEADLINE_TOLERANCE_S:
            # cut at the binding deadline: the run's is deadline_cut, never the site's timeout; the page's own
            # allowance, which may span hops, is total_timeout
            record["outcome"], body = ("deadline_cut" if left[1] == "run_deadline" else "total_timeout"), None
            record.pop("location", None)
            record.pop("status", None)
        if stream is not None and "sink" in stream:
            sink, whole = stream.pop("sink"), record["outcome"] == "ok"
            stream["interrupted"] = record["outcome"] not in ("ok", "truncated")
            try:
                if record["outcome"] == "truncated" and callable(getattr(sink, "cut_at_bound", None)):
                    sink.cut_at_bound()  # optional: the sink names this fetcher's byte bound as its stop
                stream["result"] = sink.close(complete=whole)
            except Exception as error:  # noqa: BLE001 - a sink's failure is recorded; the request is still journaled
                stream["interrupted"] = True
                record["sink_error"] = type(error).__name__
        self.requests.append(record)
        self._log({**record, "phase": "done"})
        return record, body

    def _journal_cut(self, record: dict[str, Any], phase: str) -> None:
        """A sent request that a stop cut: recorded and journaled once as deadline_cut (contract 11.9)."""
        if record.get("outcome") is None:
            record.update(outcome="deadline_cut", cut_phase=phase)
            self.requests.append(record)
            self._log({**record, "phase": "done"})

    def _connection(self, record: dict[str, Any], scheme: str, host: str, port: int, pinned: str,
                    limits: FetchLimits) -> Any:
        """The pinned connection for one counted request, built and not yet connected (http.client connects on the
        request). A stop seen once it is built is a cut: nothing is sent, the request is uncounted and journaled as
        deadline_cut (cut_phase send), and DeadlineReached is raised."""
        if scheme == "https":
            connection: Any = _PinnedHTTPS(host, port, pinned, limits, self.ssl_context)
        else:
            connection = _PinnedHTTP(host, port, pinned, limits)
        if self.should_stop is not None and self.should_stop():
            connection.close()
            self.budget.used -= 1  # never sent, so never counted
            record.update(n=None, outcome="deadline_cut", cut_phase="send")
            self.requests.append(record)
            self._log({**record, "phase": "done"})
            raise DeadlineReached
        return connection

    # -- robots.txt per origin ----------------------------------------------

    def _robots_verdict(self, url: str) -> str:
        """allowed, allowed_all, disallowed, blocked, unreachable, redirect_unfollowable, dns_unresolved,
        address_refused or messaging_host_refused under the origin's robots.txt."""
        origin = _origin(url)
        if origin not in self._robots:
            verdict = self._read_robots(origin)
            if verdict in ("deadline_cut", "total_timeout", "budget_exhausted"):
                return verdict  # a deadline's cut or a ledger refusal is this read's, never kept as the origin's
            self._robots[origin] = verdict
        rules = self._robots[origin]
        if isinstance(rules, str):
            return rules
        return "allowed" if robots_allows(rules, url) else "disallowed"

    def _read_robots(self, origin: tuple[str, str, int]) -> Any:
        url = _origin_text(origin) + "/robots.txt"
        seen = {url}
        for _hop in range(self.limits.max_robots_hops + 1):
            record, body = self._robots_request(url)
            status = record.get("status")
            if record["outcome"] == "deadline_cut" or (
                    record.get("clip") == "page_deadline" and record["outcome"] == "total_timeout"):
                return record["outcome"]  # the page outcome is then this, never robots_unreachable
            if record["outcome"] in ("address_refused", "dns_unresolved", "messaging_host_refused"):
                return record["outcome"]
            if record["outcome"] == "redirect":
                location = urljoin(url, record["location"])
                refusal = robots_redirect_refusal(url, location)
                if refusal is not None:
                    # Neither a server nor a network error: the location is one this fetcher does not
                    # request. Named for what it is; still never read as allowed.
                    return "redirect_unfollowable"
                following = exact_key(location)
                if following in seen or self._host_blocked(_origin(following)[1]):
                    return "unreachable"  # a loop or a blocked host
                seen.add(following)
                url = following
                continue
            if status in BLOCKING:
                self._blocked.add(origin[1])
                return "blocked"
            if status is not None and 400 <= status < 500:
                return "allowed_all"
            if record["outcome"] == "body_budget_exhausted":
                return "budget_exhausted"  # the rules were never read: not allowed, and not the origin's error
            if body is None or status != 200:
                return "unreachable"
            text = body.decode("utf-8-sig", "replace")
            self._sitemaps[origin] = robots_sitemap_lines(text, url)  # read with the rules: no second request
            return parse_robots(text)
        # A sixth redirect. RFC 9309 §2.3.1.2 lets it be treated as unavailable (§2.3.1.3: access
        # allowed); treating it as unreachable (disallow) is deliberately stricter than the RFC.
        return "unreachable"

    def _robots_request(self, url: str) -> tuple[dict[str, Any], bytes | None]:
        """One robots.txt hop: sent, or, with a shared cache, the answer another fetcher got for the same request."""
        if self.robots_cache is None:
            return self._send(url, "robots", self.limits.max_robots_bytes, truncate=True)
        self._check_deadline()  # a reused answer is still a step of this read: none after the deadline
        key = (url, "robots", self.limits.max_robots_bytes)
        left = self._left()
        if left is not None and left[0] <= 0:
            return self.expired_before_send(url, "robots", "robots_wait")
        record, body, reused = self.robots_cache.answer(
            key, lambda: self._send(url, "robots", self.limits.max_robots_bytes, truncate=True),
            None if left is None else left[0])
        if record is None:  # waited out the time left for another fetcher's flight of the same robots.txt
            if left[1] == "run_deadline":
                raise DeadlineReached
            return self.expired_before_send(url, "robots", "robots_wait")
        if reused:
            line = {"n": None, "kind": "robots", "origin": record.get("origin"), "phase": "reused",
                    "outcome": record.get("outcome"), "status": record.get("status")}
            self.requests.append(line)
            self._log(line)
            record = {**record, "n": None}
        return record, body

    def _host_blocked(self, host: str) -> bool:
        """host was blocked; under the canonical policy, www.host and host count as one site, so either blocks."""
        pair = _bare(host) if host.startswith("www.") else "www." + host
        return host in self._blocked or (self.canonical_redirects and pair in self._blocked)

    def _check_deadline(self) -> None:
        if self.should_stop is not None and self.should_stop():
            raise DeadlineReached

    def _left(self) -> tuple[float, str] | None:
        """(seconds left, the binding deadline: "run_deadline" or "page_deadline"), recomputed now, or None without deadline_remaining.
        No run time left is DeadlineReached: nothing is resolved, sent or counted. Page time may be <= 0."""
        if self.deadline_remaining is None:
            return None
        run = self.deadline_remaining()
        if run <= 0:
            raise DeadlineReached
        if self._page_deadline is None:
            return run, "run_deadline"
        page = self._page_deadline - self.clock()
        return (run, "run_deadline") if run <= page else (page, "page_deadline")

    def deadline_left(self) -> tuple[float, str] | None:
        """(seconds left, the binding deadline) for a caller's own bounded step during a request (the stream
        scanner); None without deadline_remaining. Never raises: none left is 0."""
        try:
            left = self._left()
        except DeadlineReached:
            return 0.0, "run_deadline"
        return None if left is None else (max(left[0], 0.0), left[1])

    def time_left(self) -> float | None:
        """deadline_left's seconds, or None."""
        left = self.deadline_left()
        return None if left is None else left[0]

    def _clipped_limits(self, record: dict[str, Any]) -> tuple[FetchLimits, tuple[float, str] | None]:
        """This request's limits: connect, read gap and total each lowered to the time left; the record gets
        clipped_to_s (the smallest lowered value) and clip (the binding deadline) only when one was lowered by more
        than DEADLINE_TOLERANCE_S."""
        left = self._left()
        if left is None or left[0] <= 0:
            return self.limits, left
        limits = replace(self.limits, connect_timeout_s=min(self.limits.connect_timeout_s, left[0]),
                         read_gap_s=min(self.limits.read_gap_s, left[0]), total_s=min(self.limits.total_s, left[0]))
        lowered = [value for value, limit in ((limits.connect_timeout_s, self.limits.connect_timeout_s),
                                              (limits.read_gap_s, self.limits.read_gap_s),
                                              (limits.total_s, self.limits.total_s))
                   if value < limit - DEADLINE_TOLERANCE_S]  # the page deadline always shaves a little off total_s
        if lowered:
            record.update(clipped_to_s=round(min(lowered), 3), clip=left[1])
        return limits, left

    def expired_before_send(self, url: str, kind: str, phase: str) -> tuple[dict[str, Any], None]:
        """The page's own allowance ran out while this request waited (a robots flight, a host lock): recorded with
        its kind and origin, nothing sent or counted."""
        return self._page_expired({"n": None, "kind": kind, "origin": _origin_text(_origin(url))}, phase)

    def _page_expired(self, record: dict[str, Any], phase: str) -> tuple[dict[str, Any], None]:
        """The page's own allowance ran out before this request could be sent: recorded, nothing sent or counted."""
        record.update(outcome="total_timeout", clip="page_deadline", cut_phase=phase)
        self.requests.append(record)
        self._log(record)
        return record, None

    def robots_sitemaps(self, url: str) -> list[str] | None:
        """The Sitemap: lines of the robots.txt already read for url's origin, or None when it was not read
        (or not as a 200 text). Nothing is requested here."""
        origin = _origin(url)
        return self._sitemaps.get(origin) if origin in self._robots else None

    # -- a page, with its redirects --------------------------------------------

    def fetch_page(self, url: str, chain: list[str] | None = None) -> dict[str, Any]:
        """Outcome of one page: its final record, the hops taken and, when kept, the HTML bytes.

        chain, when given, receives the exact form of every page URL actually sent, in order (the URL itself,
        then each followed redirect); a request refused before sending (DNS, the address policy, a messaging
        host) is not listed. A caller can audit how the final URL was reached. The returned record is unchanged
        by it. With deadline_remaining, the page deadline (now plus total_s) bounds every hop of this call."""
        if self.deadline_remaining is None:
            return self._fetch_page(url, chain)
        self._page_deadline = self.clock() + self.limits.total_s
        try:
            return self._fetch_page(url, chain)
        finally:
            self._page_deadline = None

    def _fetch_page(self, url: str, chain: list[str] | None) -> dict[str, Any]:
        reason = self.page_url_rule(url)
        if reason is not None:
            return {"outcome": "excluded", "reason": reason, "hops": 0}
        current, hops = exact_key(url), 0
        if current is None:
            return {"outcome": "uncomparable", "hops": 0}
        followed: list[str] = []

        def out(result: dict[str, Any]) -> dict[str, Any]:
            if not self.record_redirects:
                return {k: v for k, v in result.items() if k != "redirect_class"}
            return {**result, "redirect_classes": list(followed)} if followed else result

        while True:
            host = _origin(current)[1]
            if self._host_blocked(host):
                return out({"outcome": "host_blocked", "hops": hops})
            verdict = self._robots_verdict(current)
            if verdict not in {"allowed", "allowed_all"}:
                named = {"disallowed": "robots_disallowed", "unreachable": "robots_unreachable",
                         "redirect_unfollowable": "robots_redirect_unfollowable",
                         "budget_exhausted": "robots_budget_exhausted"}
                return out({"outcome": named.get(verdict, verdict), "hops": hops})
            streamed: dict[str, Any] | None = {} if self.page_stream is not None else None
            record, body = self._send(current, "page", self.limits.max_body_bytes, stream=streamed)
            if chain is not None and record.get("n") is not None:  # counted, so sent
                chain.append(current)
            status = record.get("status")
            if record["outcome"] == "redirect":
                location = urljoin(current, record["location"])
                unsafe = target_safety(location)  # a redirect's target is never an acquisition url_from
                if unsafe is not None:
                    return out({"outcome": "redirect_unsafe", "reason": unsafe, "hops": hops})
                move, klass = redirect_move(current, location), redirect_class(current, location)
                if move is not None and not (self.canonical_redirects and klass in CANONICAL_CLASSES):
                    return out({"outcome": "redirect_not_followed", "move": move, "redirect_class": klass,
                                "hops": hops})
                if hops >= self.limits.max_page_hops:
                    return out({"outcome": "too_many_redirects", "hops": hops})
                current, hops = exact_key(location), hops + 1
                followed.append(klass)
                if current is None:
                    return out({"outcome": "redirect_uncomparable", "hops": hops})
                continue
            if status in BLOCKING:
                self._blocked.add(host)
                return out({"outcome": "blocked", "status": status, "hops": hops})
            if streamed and record.get("sink_error"):
                return out({"outcome": "stream_error", "error_type": record["sink_error"], "hops": hops})
            if streamed and "result" in streamed and not streamed["interrupted"]:
                return out({"outcome": "fetched" if record["outcome"] == "ok" else "fetched_truncated",
                            "hops": hops, "final_url": current, "charset": record.get("charset"),
                            "stream": streamed["result"]})
            if record["outcome"] != "ok":
                return out({"outcome": record["outcome"], "hops": hops})
            if status != 200:
                return out({"outcome": "http_status", "status": status, "hops": hops})
            if record.get("content_type") not in HTML_TYPES or body is None:
                return out({"outcome": "not_html", "hops": hops})
            return out({"outcome": "fetched", "hops": hops, "final_url": current, "charset": record.get("charset"),
                        "body": body})


def _overrun(body: bytes, cap: int, truncate: bool) -> tuple[bytes, str]:
    """A body read past its cap: too_large, or for a truncating read the part up to the cap, cut at its last line
    break (a cut last line could widen a rule, so it is dropped)."""
    if not truncate:
        return b"", "too_large"
    kept = body[:cap]
    cut = max(kept.rfind(b"\n"), kept.rfind(b"\r"))
    return (kept[:cut + 1], "ok") if cut >= 0 else (b"", "too_large")


def _cut_short(response: http.client.HTTPResponse, inflater: Any) -> bool:
    """Whether a body read to its end is cut short: http.client's read1 answers an early close with b"", so a
    Content-Length still unmet, or a compressed stream that never reached its end, is a truncated body. A compressed
    stream that ended is whole once the transport ended too (bytes after it are refused by the reader)."""
    return (inflater is not None and not inflater.eof) or bool(response.length)


def _inflate_step(inflater: Any, chunk: bytes, room: int) -> tuple[bytes, str]:
    """(inflated chunk, failure outcome or ""). A byte after the coded stream's end, whether in this chunk or a later
    one (a second member, trailing data), is unsupported_coding: the stream's end is not the body's end."""
    if inflater.eof:
        return b"", "unsupported_coding"
    try:
        out = inflater.decompress(chunk, room)
    except zlib.error:
        return b"", "decode_error"
    return out, "unsupported_coding" if inflater.eof and inflater.unused_data else ""


STREAM_STEP = 1 << 20  # at most this many inflated bytes per decompress call when streaming


def _inflate(inflater: Any, data: bytes, room: Callable[[], int] = lambda: STREAM_STEP) -> Iterator[bytes]:
    """The inflated pieces of data, one at a time and each at most STREAM_STEP bytes and at most room() (read before
    each step, never below one), so that a caller that stops early never inflates the rest; zlib's unconsumed tail
    is drained here, and the end of the compressed stream ends it (anything after it is ignored)."""
    while data and not inflater.eof:
        piece = inflater.decompress(data, max(1, min(STREAM_STEP, room())))
        data = inflater.unconsumed_tail
        if piece:
            yield piece
        elif not data:
            return


def _charset(content_type: str) -> str | None:
    for parameter in content_type.split(";")[1:]:
        name, _, value = parameter.strip().partition("=")
        if name.strip().lower() == "charset" and value.strip().strip('"'):
            return value.strip().strip('"')[:40]
    return None


def _fsync_dir(directory: Path) -> None:
    handle = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def _write_new(path: Path, data: bytes) -> None:
    """Create path with data, durably; a failed write leaves no partial file behind."""
    try:
        with open(path, "xb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        _fsync_dir(path.parent)
    except FileExistsError:
        raise
    except OSError:
        path.unlink(missing_ok=True)  # created by this call ("x"), so only its own bytes go
        raise


def _one_page(page: Mapping[str, Any], targets: list[str], outdir: Path, fetcher: Fetcher) -> dict[str, Any]:
    row: dict[str, Any] = {}
    page_type = page.get("page_type_source") if page.get("page_type_status") == "present" else None
    if "page_type_status" in page:
        row["page_type_status"] = page["page_type_status"]
    fetched = fetcher.fetch_page(page["url_from"])
    body = fetched.pop("body", None)
    row.update(fetched)
    if body is not None:
        try:
            _write_new(outdir / "pages" / f"{page['id']}.html", body)
        except OSError as error:
            raise RecordWriteError("a kept page could not be written") from error
        evidence = extract_link_evidence(body, page["url_from"], targets, final_url=fetched.get("final_url"),
                                         transport_encoding=fetched.get("charset"))
        row.update({"sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body), "evidence": evidence,
                    "hypothesis": categorize(evidence, page_type_source=page_type)})
        row.pop("final_url", None)
    return row


def run_pilot(pages: Sequence[Mapping[str, Any]], outdir: Path, fetcher: Fetcher, *,
              manifest: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Fetch each page that has usable exact targets, keep its HTML and evidence, and stop at the cap.

    pages: {"id", "url_from", "targets": [...]}. A page without a usable target
    sends nothing. outdir must not exist; nothing is overwritten. A manifest, when
    given, is written to manifest.json before any lookup or request. Every
    request is logged to requests.jsonl before it is sent, so an interrupted run
    keeps its log; a log line or page that cannot be written stops the run there.
    """
    ids = [str(page["id"]) for page in pages]
    if len(set(ids)) != len(ids) or not all(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", i) for i in ids):
        raise ValueError("page ids must be unique and use only letters, digits, '_' and '-'")
    outdir.mkdir(parents=False, exist_ok=False)
    (outdir / "pages").mkdir()
    if manifest is not None:
        _write_new(outdir / "manifest.json", json.dumps(manifest, ensure_ascii=False, indent=1).encode())
    fetcher.log_path = outdir / "requests.jsonl"
    results: list[dict[str, Any]] = []
    stopped: str | None = None
    for page in pages:
        row: dict[str, Any] = {"id": page["id"]}
        targets = [t for t in page.get("targets") or [] if target_safety(t) is None and exact_key(t)]
        if stopped is not None:
            row["outcome"] = f"not_run_{stopped}"
        elif not targets:
            row["outcome"] = "no_target"
        else:
            try:
                row.update(_one_page(page, targets, outdir, fetcher))
            except BudgetExhausted:
                stopped = "budget"
                row["outcome"] = "not_run_budget"
            except RecordWriteError:
                stopped = "record"
                row["outcome"] = "record_write_failed"
            except NetworkGuardDenied:
                raise  # an offline guard's denial is never a page's error row
            except Exception as error:  # noqa: BLE001 - one page's failure never loses the run's records
                row.update({"outcome": "error", "error_type": type(error).__name__})
        results.append(row)
    summary = {
        "version": FETCH_VERSION,
        "physical_requests": fetcher.budget.used,
        "request_cap": fetcher.budget.cap,
        "stopped_at_cap": stopped == "budget",
        "record_write_failed": stopped == "record",
        "outcomes": _count(row["outcome"] for row in results),
    }
    _write_new(outdir / "results.json", json.dumps({"summary": summary, "pages": results}, ensure_ascii=False,
                                                    indent=1).encode())
    return summary


def _count(values: Iterable[str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for value in values:
        counts[value] = counts.get(value, 0) + 1
    return dict(sorted(counts.items()))


def plan(sample: Mapping[str, Any], targets: Mapping[str, Sequence[str]]) -> dict[str, Any]:
    """What a run would do, without any network: pages with usable targets and the request cap."""
    ready = [row["id"] for row in sample["sample"]
             if any(target_safety(t) is None and exact_key(t) for t in targets.get(row["id"], []))]
    return {"pages_in_sample": len(sample["sample"]), "pages_with_targets": len(ready),
            "request_cap": REQUESTS_PER_PAGE_MAX * len(ready), "limits": FetchLimits(max_requests=0).__dict__
            | {"max_requests": REQUESTS_PER_PAGE_MAX * len(ready)}, "network": "none; plan only"}


def main(argv: Sequence[str] | None = None) -> int:
    """Plan only: python tools/content_fetch.py plan SAMPLE.json TARGETS.json

    TARGETS.json maps a sample id to its exact target URLs. This prints what a
    run would do and sends nothing. The run command is tools/content_fetch_run.py.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 3 or args[0] != "plan":
        print(main.__doc__, file=sys.stderr)
        return 1
    sample = json.loads(Path(args[1]).read_text(encoding="utf-8"))
    targets = json.loads(Path(args[2]).read_text(encoding="utf-8"))
    print(json.dumps(plan(sample, targets), indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
