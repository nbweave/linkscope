# -*- coding: utf-8 -*-
"""Implementer tests for I2 of LIVE-DONOR-READS-20261004 (planner, session, whole-document DOM reading): the pins and
interface decisions the falsifiers do not cover. Fake transports and clocks only; the one subprocess is a local
stand-in for the parser child."""

from __future__ import annotations

import json
import threading
import time
from typing import Any

import pytest

from linkscope.network_guard import NetworkGuardDenied
from tests.donor_read_session_fakes import (
    Book,
    FakeClock,
    Page,
    WriteSpy,
    call_with_timeout,
    close,
    comment,
    donor,
    eligible_donors,
    field,
    html,
    join,
    new_session,
    offer,
    rows,
    run_wave,
    snapshot,
    start_and_bind,
)

CLIENT, RIVAL = "client.example", "rival.example"


def test_page_evidence_categories_equal_classify_rules() -> None:
    from linkscope.modules.classify_rules import PAGE_EVIDENCE_CATEGORIES
    from linkscope.pagereads import dom_reading

    assert dom_reading.PAGE_EVIDENCE_CATEGORIES == PAGE_EVIDENCE_CATEGORIES


def test_dom_reading_bounds_equal_the_policy() -> None:
    from linkscope.pagereads import dom_reading
    from linkscope.pipeline.donor_read_plan import POLICY

    assert dom_reading.MAX_BODY_BYTES == POLICY["max_body_bytes"]
    assert dom_reading.PARSE_TIME_LIMIT_S == POLICY["parse_time_limit_s"]
    assert dom_reading.PARSE_MEMORY_LIMIT_BYTES == POLICY["parse_memory_limit_bytes"]
    assert dom_reading.MAX_PARSERS == POLICY["max_parsers"]
    assert dom_reading.MIN_PARSE_LEFT_S == POLICY["min_parse_left_s"]


def test_donor_reads_re_exports_the_planner_policy() -> None:
    from linkscope.pipeline import donor_read_plan, donor_reads

    assert donor_reads.POLICY is donor_read_plan.POLICY
    assert donor_reads.policy_sha256 is donor_read_plan.policy_sha256


def test_fetch_limits_carry_the_policy() -> None:
    from linkscope.pipeline.donor_read_plan import POLICY
    from linkscope.pipeline.donor_reads import fetch_limits

    limits = fetch_limits(POLICY)
    assert (limits.max_requests, limits.total_s, limits.dns_timeout_s, limits.max_body_bytes) == (160, 12, 3, 2_000_000)


@pytest.mark.parametrize(("url", "code"), [
    ("ftp://x.example/a", "not_http"), ("https://u:p@x.example/a", "credentials"),
    ("https://x.example/a?q=1", "query_or_fragment"), ("https://faß.example/a", "idna_remapped_host"),
    ("https://10.0.0.1/a", "non_public_address"), ("https://localhost/a", "local_host"),
    ("https://x_y.example/a", "host_characters"), ("https://[v1.x]/a", "unparsable"),
])
def test_every_url_rule_has_a_short_code(url: str, code: str) -> None:
    from linkscope.pipeline.donor_read_plan import not_eligible_reason

    assert not_eligible_reason({"url_from": url, "is_spam": False}) == f"url_rule:{code}"


# ---- the session's half of the F3 classification wave ------------------------------------------------------------

FILLER = "<p>" + "Words about the city and its history. " * 8 + "</p>"
ARTICLE_LD = '<script type="application/ld+json">{"@context": "https://schema.org", "@type": "Article"}</script>'


def test_a_real_wave_reads_whole_partial_and_absent_documents_without_keeping_bytes() -> None:
    marker = "QZXJ-I2-MARKER"
    bodies = {
        "a": html(comment(f"https://{CLIENT}/services") + f"<p>{marker}</p>"),
        "b": html(comment(f"https://{CLIENT}/services") + f'<p><a href="https://{CLIENT}/?q=1">q</a></p>'),
        "c": html(f"<p>{marker}</p>"),
        "d": html(f'<div class="entry-content">{FILLER}<p>see <a href="https://{CLIENT}/s">them</a>.</p>{FILLER}</div>',
                  head=ARTICLE_LD),
    }
    donors = [donor(f"donor-{name}.example", "/post") for name in bodies]
    book = Book(FakeClock())
    book.passthrough = True
    for row, body in zip(donors, bodies.values()):
        book.pages[row["url_from"]] = Page(body=body)
    result, _run = run_wave(book, [(CLIENT, donors)])
    by_domain = {field(r, "donor_domain"): r for r in rows(result)}
    a, b, c, d = (by_domain[f"donor-{name}.example"] for name in "abcd")
    assert (a["outcome"], b["outcome"], c["outcome"], d["outcome"]) == (
        "read_whole", "read_partial", "read_no_subject_link", "read_whole")
    assert [(n["reading"], n["verdict"], n["scope"]) for n in a["nodes"]] == [("crowd", "admitted:whole", "whole")]
    assert [(n["reading"], n["verdict"]) for n in d["nodes"]] == [("articles", "admitted:whole")]
    assert b["nodes"][0]["verdict"] == "admitted:partial" and b["dom_complete"] is False
    assert a["encoding"] == "utf-8" and a["capture_sha256"] and a["body_bytes"] == len(bodies["a"])
    assert a["fetch_outcome"] == "fetched" and a["requests"] == 2 and a["attempted"] is True
    text = json.dumps({"rows": result.rows, "subjects": result.subjects, "totals": result.totals})
    assert marker not in text
    assert result.status == "complete" and result.totals["parses"] == 4
    assert result.window_start_s == 0.0 and result.stop_at_s == 90.0 and result.reserve_s == 30.0
    assert result.arrivals == [0] and result.snapshots[0] == (CLIENT, snapshot(donors))


def test_subject_counts_partition_the_raw_rows() -> None:
    donors = [*eligible_donors("p", 14), donor("spam.example", is_spam=True), donor("wa.me", url="https://wa.me/1")]
    result, _run = run_wave(Book(FakeClock()), [(CLIENT, donors)])
    (stats,) = result.subjects
    assert stats["selected"] + sum(stats["not_selected"].values()) == len(donors)
    assert stats["eligible"] == stats["selected"] + stats["not_selected"]["over_quota"] == 14
    assert sum(stats["outcomes"].values()) == stats["selected"] == stats["attempted"] == 12
    assert [r["id"] for r in result.rows] == [f"r{i:03d}" for i in range(1, 13)]


def test_a_complete_wave_writes_no_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.chdir(tmp_path)
    book = Book(FakeClock())
    spy = WriteSpy(monkeypatch)
    result, _run = run_wave(book, [(CLIENT, eligible_donors("nw", 3))])
    assert len(result.rows) == 3 and spy.writes == [] and list(tmp_path.iterdir()) == []


# ---- failures, discards, cancel -------------------------------------------------------------------------------------


def test_an_unexpected_reader_error_discards_the_session_and_stops_dispatch() -> None:
    book = Book(FakeClock())

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise LookupError("reader bug")

    run = new_session(book, [CLIENT])
    run.session._reader = broken
    start_and_bind(run)
    offer(run, 0, eligible_donors("rb", 3))
    result = join(run)
    close(run)
    assert result.status == "discarded:read_error:LookupError" and result.rows == []
    assert len(book.entered) == 1  # nothing dispatched after the error
    assert run.session.accounting()["requests"] == book.sent == 2


def test_a_denial_on_the_cancel_path_is_kept_and_join_returns_none() -> None:
    book = Book(FakeClock(), gated=True)
    subjects = eligible_donors("dc", 3)
    denial = NetworkGuardDenied("Offline test guard blocked socket.connect")
    for row in subjects:
        book.pages[row["url_from"]] = Page(raises=denial)
    run = new_session(book, [CLIENT])
    start_and_bind(run)
    offer(run, 0, subjects)
    book.wait_entered(1)
    book.release(1)
    end = time.monotonic() + 20
    while run.session.denial is None and time.monotonic() < end:
        time.sleep(0.01)
    run.session.cancel("collect_failed")
    book.release(10)
    assert join(run) is None
    close(run)
    assert run.session.denial is denial
    assert len(book.entered) == 1
    assert run.session.accounting()["reason"] == "collect_failed"


def test_discard_and_bad_arrivals_give_a_discarded_result_without_rows() -> None:
    for action, reason in (
        (lambda run: run.session.discard("offer_failed"), "offer_failed"),
        (lambda run: run.offer(0, CLIENT, ["not json"]), "offer_invalid"),
        (lambda run: (offer(run, 0, []), offer(run, 0, [])), "arrival_mismatch"),
        (lambda run: run.offer(1, CLIENT, []), "arrival_mismatch"),
    ):
        book = Book(FakeClock())
        run = new_session(book, [CLIENT, RIVAL])
        start_and_bind(run)
        action(run)
        result = join(run)
        close(run)
        assert result.status == f"discarded:{reason}" and result.rows == [] and book.entered == []


def test_offers_by_keyword_and_a_second_bind() -> None:
    book = Book(FakeClock())
    run = new_session(book, [CLIENT])
    start_and_bind(run)
    run.offer(j=0, domain=CLIENT, rows=snapshot(eligible_donors("kw", 2)))
    assert len(join(run).rows) == 2
    close(run)
    again = new_session(Book(FakeClock()), [CLIENT])
    start_and_bind(again)
    assert again.session.bind_wave([CLIENT], again.abort) is None
    assert join(again).status == "discarded:wave_rebound"
    close(again)


def test_close_is_bounded_and_ends_every_thread() -> None:
    book = Book(FakeClock(), threads=4, gated=True)
    run = new_session(book, [CLIENT])
    start_and_bind(run)
    offer(run, 0, eligible_donors("cl", 8))
    book.wait_entered(4)
    run.session.cancel("collect_failed")
    book.release(100)
    started = time.monotonic()
    close(run)
    assert time.monotonic() - started < 10
    assert all(not t.is_alive() for executor in book.executors for t in executor._threads)
    assert len(book.entered) == 4


def test_the_session_threads_never_start_before_a_row_is_dispatched() -> None:
    book = Book(FakeClock())
    run = new_session(book, [CLIENT, RIVAL])
    before = set(threading.enumerate())
    start_and_bind(run)
    offer(run, 0, [donor("spam.example", is_spam=True)])
    assert set(threading.enumerate()) == before and book.executors == []
    offer(run, 1, [])
    result = call_with_timeout(run.session.join, "join()")
    close(run)
    assert result.rows == [] and result.window_start_s is None
