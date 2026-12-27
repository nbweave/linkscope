"""Configured page-check outcomes and lazy-result failure policy."""

from __future__ import annotations

from types import SimpleNamespace
from itertools import permutations

import pytest

from linkscope.modules import pagecheck, plan
from linkscope.pipeline import steps
from linkscope.pipeline.concurrency import ConcurrentWorkCancelled
from linkscope.pipeline.deadline import DeadlineExceeded


URLS = ["https://client.example/", "https://client.example/a"]
GOOD = {
    "url": URLS[0], "response_code": 200, "indexable": True,
    "has_redirect": False, "checked_at": "2026-09-05T00:00:00Z",
}
BAD = {
    "url": URLS[0], "response_code": 408, "indexable": None,
    "has_redirect": None, "checked_at": None, "redirect_target": None,
}


@pytest.fixture
def boundary(monkeypatch):
    events = []
    monkeypatch.setattr(
        pagecheck, "candidate_page_urls",
        lambda raw, settings: events.append(("candidates", raw, settings)) or list(URLS),
    )
    monkeypatch.setattr(
        plan, "_merge_settings",
        lambda raw, tariffs, settings: events.append(("settings", raw, tariffs, settings)) or settings,
    )
    cfg = SimpleNamespace(page_checker=None, page_transport=None, collect_mapping=lambda: {"config": 1})
    return cfg, events


def configured(cfg, produced=None, error=None):
    def check(urls):
        assert urls == URLS
        if error is not None:
            raise error
        return produced
    cfg.page_checker = SimpleNamespace(check_pages=check)


def expected_failed():
    return [dict(BAD, url=url) for url in URLS]


@pytest.mark.parametrize("checker", [None, "bare"])
def test_no_operational_checker_skips_candidate_discovery(boundary, checker):
    cfg, events = boundary
    cfg.page_checker = pagecheck.PageChecker() if checker == "bare" else None
    assert steps.maybe_check_pages({}, cfg) is None
    assert events == []


@pytest.mark.parametrize("produced", [None, "", b"rows", {}, [], 1, {"url": ""}, [None, {}]])
def test_configured_missing_or_malformed_result_excludes_candidates(boundary, produced):
    cfg, _ = boundary
    configured(cfg, produced)
    assert steps.maybe_check_pages({}, cfg) == expected_failed()


@pytest.mark.parametrize("field,value", [("response_code", "200"), ("indexable", 1), ("has_redirect", 0)])
def test_non_boolean_or_non_integer_success_evidence_is_not_coerced(boundary, field, value):
    cfg, _ = boundary
    configured(cfg, [dict(GOOD, **{field: value})])
    assert steps.maybe_check_pages({}, cfg) == expected_failed()


def test_single_mapping_and_missing_candidate_keep_outcome_order(boundary):
    cfg, events = boundary
    configured(cfg, dict(GOOD))
    raw, tariffs = {"input": "raw"}, {"input": "tariffs"}
    assert steps.maybe_check_pages(raw, cfg, tariffs) == [GOOD, dict(BAD, url=URLS[1])]
    assert events == [
        ("settings", raw, tariffs, {"config": 1}), ("candidates", raw, {"config": 1}),
    ]


@pytest.mark.parametrize("order", list(permutations(("bad", "good", "alias"))))
def test_canonical_alias_keeps_an_observed_success_without_foreign_rows(boundary, order):
    cfg, _ = boundary
    rows = {
        "bad": dict(BAD),
        "good": dict(GOOD),
        "alias": dict(GOOD, url="https://client.example///"),
    }
    configured(cfg, [rows[key] for key in order] + [dict(GOOD, url="https://foreign.example/")])
    assert steps.maybe_check_pages({}, cfg) == [GOOD, dict(BAD, url=URLS[1])]


@pytest.mark.parametrize("kind", ["ordinary", "cancel", "deadline"])
def test_lazy_iteration_failure_preserves_the_observed_prefix(boundary, kind):
    cfg, _ = boundary
    errors = {
        "ordinary": ValueError("iterator"),
        "cancel": ConcurrentWorkCancelled("iterator"),
        "deadline": DeadlineExceeded("own_http", "iterator", global_expired=False),
    }

    def rows():
        yield dict(GOOD)
        raise errors[kind]

    configured(cfg, rows())
    assert steps.maybe_check_pages({}, cfg) == [GOOD, dict(BAD, url=URLS[1])]


@pytest.mark.parametrize("kind", ["ordinary", "cancel", "deadline"])
def test_invocation_failure_and_cancellation_are_distinct(boundary, kind):
    cfg, _ = boundary
    errors = {
        "ordinary": ValueError("call"),
        "cancel": ConcurrentWorkCancelled("call"),
        "deadline": DeadlineExceeded("own_http", "call", global_expired=True),
    }
    configured(cfg, error=errors[kind])
    if kind == "ordinary":
        assert steps.maybe_check_pages({}, cfg) == expected_failed()
    else:
        with pytest.raises(type(errors[kind])) as caught:
            steps.maybe_check_pages({}, cfg)
        assert caught.value is errors[kind]


def test_custom_pagechecker_override_without_transport_remains_operational(boundary):
    cfg, _ = boundary

    class Custom(pagecheck.PageChecker):
        def check_pages(self, urls):
            return dict(GOOD)

    cfg.page_checker = Custom()
    assert steps.maybe_check_pages({}, cfg) == [GOOD, dict(BAD, url=URLS[1])]
