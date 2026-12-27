# -*- coding: utf-8 -*-
"""Implementer tests for contract LIVE-DONOR-READS-20261004 sections 12.1, 12.3, 12.4 and 12.6 (the producer API and
the session's accounting); the falsifiers are test_donor_read_context.py and test_donor_read_quiescence.py."""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace
from typing import Any

from linkscope.pagereads.evidence import exact_key
from linkscope.pagereads.reading_context import context_sha256, reading_context
from linkscope.pipeline import _execution, _run_state
from linkscope.pipeline.donor_reads import _takes_parsers
from tests.donor_read_session_fakes import Book, FakeClock, new_session


def test_reading_context_keys_urls_and_sorts_targets() -> None:
    url = "HTTPS://Donor.Example/p#frag"
    context = reading_context(url, None, "client.example", b"utf-8", ["https://b.example/x", None, "https://a.example/y",
                                                                       "https://b.example/x"])
    assert context == {"url_from": exact_key(url) or url, "final_url": None, "subject": "client.example",
                       "transport_encoding": None,
                       "targets": sorted({exact_key("https://b.example/x"), exact_key("https://a.example/y")})}
    assert reading_context(url, url, "s", "utf-8", [])["transport_encoding"] == "utf-8"
    assert reading_context(context["url_from"], None, "client.example", None, [])["url_from"] == context["url_from"]


def test_context_sha256_is_the_documented_digest() -> None:
    context = reading_context("https://d.example/p", "https://d.example/p", "s.example", None, [])
    text = json.dumps({"capture": "ab" * 32, **context}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert context_sha256("ab" * 32, context) == hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert context_sha256("cd" * 32, context) != context_sha256("ab" * 32, context)


def test_takes_parsers_by_keyword_or_var_keywords_only() -> None:
    def named(body: Any, *, parsers: Any = None) -> None: ...
    def var(body: Any, **kwargs: Any) -> None: ...
    def neither(body: Any, *, left: Any) -> None: ...
    assert _takes_parsers(named) and _takes_parsers(var) and not _takes_parsers(neither)


def test_a_fresh_session_accounts_no_unresolved_resolvers() -> None:
    run = new_session(Book(FakeClock(1000.0), threads=1), ["client.example"], reserve_s=30.0)
    assert run.session.accounting()["unresolved_resolvers"] == 0


def _progress(session: Any) -> _run_state._StageProgress:
    return _run_state._StageProgress(values={}, donor_session=session)


def test_close_records_the_counts_and_reconcile_raises_incomplete_naming_both() -> None:
    class Session:
        denial = None

        def cancel(self, reason: str) -> None: ...
        def close(self) -> None: ...
        def accounting(self) -> dict[str, int]:
            return {"abandoned_threads": 2, "unresolved_resolvers": 1}

    progress = _progress(Session())
    execution = SimpleNamespace(progress=progress)
    try:
        _execution._PipelineExecution._reconcile_donor_reads(execution)
    except _run_state._StageIncomplete as error:
        assert "abandoned_threads=2" in str(error) and "unresolved_resolvers=1" in str(error)
    else:
        raise AssertionError("an unresolved close did not raise _StageIncomplete")


def test_a_denial_keeps_precedence_over_unresolved_work() -> None:
    marker = RuntimeError("denial")

    class Session:
        denial = marker

        def cancel(self, reason: str) -> None: ...
        def close(self) -> None: ...
        def accounting(self) -> dict[str, int]:
            return {"abandoned_threads": 1, "unresolved_resolvers": 1}

    execution = SimpleNamespace(progress=_progress(Session()))
    try:
        _execution._PipelineExecution._reconcile_donor_reads(execution)
    except RuntimeError as error:
        assert error is marker
    else:
        raise AssertionError("the denial was not raised")
