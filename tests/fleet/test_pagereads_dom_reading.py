# -*- coding: utf-8 -*-
"""Falsifier for contract LIVE-DONOR-READS-20261004 v2, section 5.3 (linkscope/pagereads/dom_reading.read_whole_document):
the readings of a fetched page equal the C1-DOM tools' (f3ec21b: full_dom_sidecar._after_parse/_nodes/_links/
_node_verdict, known_source_sidecar._node_readings, known_source_read._occurrence_id, contract C1-DOM v2 with
amendments 1-12) on the same bytes.

The expected readings below were produced once, offline, by running those C1-DOM functions at f3ec21b on exactly these
byte strings (subject subject.example, page https://d1.example/post1, final URL the same, the transport charset as
given, the vendor-loss gate off because a live read has no lost row), and are written here as literals: this file
imports no tools module. Node ids are dom1:<sha256 of the bytes>:<preorder>. html5lib comes from the content-evidence
group the test command installs.

Assumptions beyond the contract's names (listed in the report):
- read_whole_document(body, url_from, targets, *, subject, final_url, transport_encoding, left) mirrors
  extract_dom_provenance's arguments; `left` is the session's callable left();
- the reading (attributes or keys) has "outcome", "dom_complete", "capture_sha256" and "nodes"; each node has
  "node_id", the link key as "key" or "link_key" (exact_key of the link), "reading", "basis", "verdict" and
  "scope"; an admitted node's verdict starts with "admitted" (or is empty), any other is the C1-DOM reason;
- a C1-DOM class B parser limit is "unavailable:parser_limit:<kind>" and a class C code "non_admissible:<code>";
- the 2-parser semaphore is module level (it holds across calls), and extract_dom_provenance is reached through
  linkscope.pagereads.evidence, whose _parse_isolated is looked up when called.
"""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Mapping
from typing import Any

import pytest

pytest.importorskip("html5lib")  # the content-evidence group; no import node names it (the 2.5 guard)

SUBJECT = "subject.example"
LINK = f"https://{SUBJECT}/services"
K2 = f"https://{SUBJECT}/about"
PAGE = "https://d1.example/post1"
FILLER = "<p>" + "Words about the city and its history. " * 8 + "</p>"
UTF8 = '<meta charset="utf-8">'
ARTICLE_LD = '<script type="application/ld+json">{"@context": "https://schema.org", "@type": "Article"}</script>'
PROFILE_LD = '<script type="application/ld+json">{"@context": "https://schema.org", "@type": "ProfilePage"}</script>'
WAIT_S = 20.0


def html(body: str, head: str = "") -> bytes:
    return f"<!DOCTYPE html><html><head>{head}</head><body>{body}</body></html>".encode()


def comment(href: str = LINK, text: str = "them") -> str:
    return f'<div class="comment"><p>see <a href="{href}">{text}</a></p></div>'


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def dom() -> Any:
    import importlib

    return importlib.import_module("linkscope.pagereads.dom_reading")


def evidence() -> Any:
    import importlib

    return importlib.import_module("linkscope.pagereads.evidence")


def field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def read(body: bytes, *, targets: tuple[str, ...] = (LINK,), subject: str = SUBJECT, charset: str | None = None,
         left: float = 60.0) -> Any:
    return dom().read_whole_document(body, PAGE, list(targets), subject=subject, final_url=PAGE,
                                     transport_encoding=charset, left=lambda: left)


# (preorder, link kind, key, reading, basis, verdict, scope), from the C1-DOM tools at f3ec21b
COMMENT_NODE = (5, "target", LINK, "crowd", ["location:comment"], "admitted", "whole")
VECTORS: dict[str, tuple[bytes, str | None, tuple[str, ...], str, bool | None, list[tuple[Any, ...]]]] = {
    "comment": (html(comment()), None, (LINK,), "read_whole", True, [COMMENT_NODE]),
    "comment_labelled": (html(comment()), "utf-8", (LINK,), "read_whole", True, [COMMENT_NODE]),
    "comment_no_targets": (html(comment()), None, (), "read_whole", True,
                           [(5, "additional", LINK, "crowd", ["location:comment"], "admitted", "whole")]),
    "unreadable_subject_link_elsewhere": (
        html(comment() + f'<p><a href="https://{SUBJECT}/?q=1">q</a></p>'), None, (LINK,), "read_partial", False,
        [(5, "target", LINK, "crowd", ["location:comment"], "admitted", "partial")]),
    "percent_encoded_subject_host": (
        html(comment() + '<p><a href="https://%73ubject.example/x">x</a></p>', head=UTF8), None, (LINK,),
        "read_partial", False, [(6, "target", LINK, "crowd", ["location:comment"], "admitted", "partial")]),
    "unreadable_non_subject_anchors": (
        html(comment() + '<p><a href="https://%61bc.example/">x</a></p><p><a href="https://straße.example/">y</a></p>',
             head=UTF8), None, (LINK,), "read_whole", True,
        [(6, "target", LINK, "crowd", ["location:comment"], "admitted", "whole")]),
    "wrapper_elsewhere": (
        html(comment() + f'<p><a href="https://go.example/out?u=https://{SUBJECT}/">w</a></p>'), None, (LINK,),
        "read_whole", True, [COMMENT_NODE]),
    "no_subject_link": (html("<p>nothing about the subject</p>"), None, (LINK,), "read_no_subject_link", True, []),
    "link_only_inside_markup_comment": (
        html(f'<p>words</p><!-- <a href="{LINK}">x</a> -->'), None, (LINK,), "read_no_subject_link", True, []),
    "footer_copy": (
        html(comment() + f'<footer><a href="{LINK}">us</a></footer>'), None, (LINK,), "read_whole", True,
        [COMMENT_NODE, (7, "target", LINK, "unknown", ["location:outside_editorial"], "unknown_reading", None)]),
    "additional_link": (
        html(comment() + comment(K2, "about")), None, (LINK,), "read_whole", True,
        [COMMENT_NODE, (8, "additional", K2, "crowd", ["location:comment"], "admitted", "whole")]),
    "svg_only_subject_link": (
        html(f'<p>words</p><svg><a href="https://{SUBJECT}/logo">l</a></svg>'), None, (LINK,), "read_partial", False,
        []),
    "article": (
        html(f'<div class="entry-content">{FILLER}<p>see <a href="{LINK}">them</a> here.</p>{FILLER}</div>',
             head=ARTICLE_LD), None, (LINK,), "read_whole", True,
        [(7, "target", LINK, "articles", ["location:editorial", "page:corroborated"], "admitted", "whole")]),
    "profile": (
        html(f'<div class="profile"><p>Our profile <a href="{LINK}">site</a></p></div>', head=PROFILE_LD), None,
        (LINK,), "read_whole", True,
        [(6, "target", LINK, "submits", ["location:profile", "page:corroborated"], "admitted", "whole")]),
    "conflicting_container": (
        html(f'<div class="comment sidebar"><p>see <a href="{LINK}">them</a></p></div>'), None, (LINK,),
        "read_whole", True,
        [(5, "target", LINK, "unknown", ["location:conflicting_container"], "unknown_reading", None)]),
    "base_on_subject": (html(comment(), head=f'<base href="https://www.{SUBJECT}/x/">'), None, (LINK,),
                        "non_admissible:base_on_subject", None, []),
    "base_unparseable": (html(comment(), head='<base href="http://[::1">'), None, (LINK,),
                         "non_admissible:base_unparseable", None, []),
    "undeclared_non_ascii": (html(comment() + "<p>café</p>"), None, (LINK,),
                             "non_admissible:charset_undeclared_non_ascii", None, []),
    "late_charset_declaration": (html(comment() + "<p>" + "x" * 1100 + '</p><meta charset="windows-1251">'), None,
                                 (LINK,), "non_admissible:charset_late_declaration", None, []),
    "occurrence_cap": (html('<div class="comment">' + f'<p><a href="{LINK}">x</a></p>' * 21 + "</div>"), None,
                       (LINK,), "unavailable:parser_limit:occurrence_cap", None, []),
    "subject_anchor_cap": (
        html(comment() + "".join(f'<a href="https://go.example/out?u=https://{SUBJECT}/{i}">w</a>' for i in range(65))),
        None, (LINK,), "unavailable:parser_limit:subject_anchor_cap", None, []),
}


def _verdict(value: Any) -> str:
    return "admitted" if not value or str(value).startswith("admitted") else str(value)


def _nodes(reading: Any) -> list[tuple[Any, ...]]:
    out = []
    for node in field(reading, "nodes") or []:
        key = field(node, "key") or field(node, "link_key")
        out.append((field(node, "node_id"), key, field(node, "reading"), list(field(node, "basis") or []),
                    _verdict(field(node, "verdict")), field(node, "scope")))
    return sorted(out, key=lambda n: (int(str(n[0]).rsplit(":", 1)[-1]), str(n[1])))


@pytest.mark.parametrize("name", sorted(VECTORS))
def test_readings_equal_the_c1_dom_tools_on_the_same_bytes(name: str) -> None:
    body, charset, targets, outcome, complete, nodes = VECTORS[name]
    reading = read(body, targets=targets, charset=charset)
    assert field(reading, "outcome") == outcome
    capture = sha(body)
    if outcome.startswith("read_"):
        assert field(reading, "dom_complete") is complete
        assert field(reading, "capture_sha256") == capture
    expected = sorted([(f"dom1:{capture}:{p}", key, hyp, basis, verdict, scope)
                       for p, _kind, key, hyp, basis, verdict, scope in nodes],
                      key=lambda n: (int(n[0].rsplit(":", 1)[-1]), n[1]))
    assert _nodes(reading) == expected
    assert "lost" not in repr(reading).lower()


def test_one_changed_byte_gives_a_new_capture_sha_and_new_node_ids() -> None:
    one, two = html(comment()), html(comment(text="thex"))
    first, second = _nodes(read(one)), _nodes(read(two))
    assert [n[0] for n in first] == [f"dom1:{sha(one)}:5"]
    assert [n[0] for n in second] == [f"dom1:{sha(two)}:5"]


def test_the_same_href_at_two_positions_gives_two_node_ids() -> None:
    body = html(comment() + comment(text="again"))
    ids = [n[0] for n in _nodes(read(body))]
    assert len(ids) == 2 and len(set(ids)) == 2 and all(i.startswith(f"dom1:{sha(body)}:") for i in ids)


def test_an_ambiguous_subject_host_is_not_admissible() -> None:
    reading = read(html(comment("https://faß.example/x")), targets=(), subject="faß.example")
    assert field(reading, "outcome") == "non_admissible:subject_host_ambiguous"
    assert not field(reading, "nodes")


# ======================================================================================================================
# Bounds: the parse call, the parse bound, the parse budget, parser limits, two parsers at most
# ======================================================================================================================


class ParseSpy:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, answer: Any = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.parses: list[tuple[float, int]] = []
        module = evidence()
        real_extract, real_parse = module.extract_dom_provenance, module._parse_isolated

        def extract(*args: Any, **kwargs: Any) -> Any:
            self.calls.append({"args": args, **kwargs})
            return real_extract(*args, **kwargs)

        def parse(payload: Any, time_limit: float, memory_limit: int) -> Any:
            self.parses.append((time_limit, memory_limit))
            if answer is not None:
                return answer(payload, time_limit, memory_limit)
            return real_parse(payload, time_limit, memory_limit)

        monkeypatch.setattr(module, "extract_dom_provenance", extract)
        monkeypatch.setattr(dom(), "extract_dom_provenance", extract, raising=False)
        monkeypatch.setattr(module, "_parse_isolated", parse)


@pytest.mark.parametrize(("left", "time_limit"), [(60.0, 10.0), (4.5, 4.5), (1.0, 1.0)])
def test_the_parse_gets_the_contract_bounds(monkeypatch: pytest.MonkeyPatch, left: float, time_limit: float) -> None:
    spy = ParseSpy(monkeypatch)
    reading = read(html(comment()), charset="utf-8", left=left)
    assert field(reading, "outcome") == "read_whole"
    assert len(spy.calls) == 1 and spy.parses == [(pytest.approx(time_limit), 1 << 30)]
    call = spy.calls[0]
    assert call["max_bytes"] == 2_000_000 and call["memory_limit"] == 1 << 30
    assert call["time_limit"] == pytest.approx(time_limit)
    assert call["subject"] == SUBJECT and call["final_url"] == PAGE and call["transport_encoding"] == "utf-8"


def test_less_than_one_second_left_abstains_without_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    spy = ParseSpy(monkeypatch)
    reading = read(html(comment()), left=0.999)
    assert field(reading, "outcome") == "abstained:parse_budget"
    assert spy.parses == []


def _sized(size: int) -> bytes:
    base = html(comment() + "<p></p>")
    body = html(comment() + "<p>" + "x" * (size - len(base)) + "</p>")
    assert len(body) == size
    return body


def test_a_body_of_two_million_bytes_is_parsed(monkeypatch: pytest.MonkeyPatch) -> None:
    spy = ParseSpy(monkeypatch)
    reading = read(_sized(2_000_000))
    assert field(reading, "outcome") == "read_whole" and len(spy.parses) == 1


def test_a_body_over_two_million_bytes_is_never_parsed(monkeypatch: pytest.MonkeyPatch) -> None:
    spy = ParseSpy(monkeypatch)
    reading = read(_sized(2_000_001))
    outcome = field(reading, "outcome")
    assert isinstance(outcome, str) and not outcome.startswith(("read_", "non_admissible:"))
    assert spy.parses == [] and not field(reading, "nodes")


@pytest.mark.parametrize("kind", ["time", "memory", "signal", "recursion"])
def test_a_parser_limit_is_unavailable(monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    ParseSpy(monkeypatch, answer=lambda *_: {"status": "input_too_complex", "limit": kind})
    reading = read(html(comment()))
    assert field(reading, "outcome") == f"unavailable:parser_limit:{kind}"
    assert not field(reading, "nodes")


def test_a_parser_crash_is_parser_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def crash(*_: Any) -> Any:
        raise evidence().EvidenceError("content parser failed with exit 4: ValueError")

    ParseSpy(monkeypatch, answer=crash)
    reading = read(html(comment()))
    assert field(reading, "outcome") == "unavailable:parser_error"
    assert not field(reading, "nodes")


@pytest.mark.parametrize(("callers", "peak"), [(1, 1), (2, 2), (3, 2)])
def test_at_most_two_parsers_run_at_once(monkeypatch: pytest.MonkeyPatch, callers: int, peak: int) -> None:
    lock, cond = threading.Lock(), threading.Condition()
    state = {"active": 0, "peak": 0}
    release = threading.Event()
    real = evidence()._parse_isolated

    def held(payload: Any, time_limit: float, memory_limit: int) -> Any:
        with cond:
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
            cond.notify_all()
        try:
            if not release.wait(WAIT_S):
                raise AssertionError("never released")
            return real(payload, time_limit, memory_limit)
        finally:
            with lock:
                state["active"] -= 1

    ParseSpy(monkeypatch, answer=held)
    results: list[Any] = [None] * callers
    threads = [threading.Thread(target=lambda i=i: results.__setitem__(i, read(html(comment()))), daemon=True)
               for i in range(callers)]
    for thread in threads:
        thread.start()
    with cond:
        assert cond.wait_for(lambda: state["active"] >= peak, timeout=WAIT_S)
        cond.wait(timeout=0.3)  # room for a third parse that must not start
        observed = state["peak"]
    release.set()
    for thread in threads:
        thread.join(WAIT_S)
        assert not thread.is_alive()
    assert observed == peak
    assert [field(r, "outcome") for r in results] == ["read_whole"] * callers
