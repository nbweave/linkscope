# -*- coding: utf-8 -*-
"""Page checks for TZ 9.2. FakeTransport only; sockets blocked."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from threading import Barrier, Event, Lock
from typing import Any

import pytest

from linkscope.modules.pagecheck import (
    FakeTransport,
    PageChecker,
    PageResponse,
    check_pages,
    resolve_page_checker,
)
from linkscope.modules.plan import build_plan
from linkscope.modules.analysis import ZeroCompetitorMeanError
from linkscope.pipeline import runner as pipeline_runner
from linkscope.pipeline.deadline import RunDeadline
from linkscope.pipeline.diagnostics import FailureSituation
from linkscope.pipeline.page_session import PageCheckSession
from linkscope.pipeline.runner import run_pipeline
from linkscope.pipeline.status import ResultStatus
from linkscope.sources.fixture import FixtureSource
from tests.offline_ahrefs import block_sockets
from tests.test_plan import (
    BAR,
    BAZ,
    FOO,
    HOME,
    QUX,
    STAMP,
    VISIBLE_KEYWORDS,
    VISIBLE_URLS,
    _checks,
    _raw,
    _tariffs,
)

CLIENT = "client.example"
RIVALS3 = ("rival-a.example", "rival-b.example", "rival-c.example")
CHECKED_AT = datetime(2026, 8, 18, tzinfo=timezone.utc)
CHECKED_STAMP = "2026-08-18T00:00:00Z"

HOME_LIVE = "https://client.example/"
WIDGETS = "https://client.example/widgets"
PRICING = "https://client.example/pricing"
GUIDE = "https://client.example/guide"

HTML_OK = "<html><head><title>ok</title></head><body>hi</body></html>"
HTML_NOINDEX = (
    '<html><head><meta name="robots" content="noindex, nofollow"></head>'
    "<body>hidden</body></html>"
)
HTML_NOINDEX_UPPER = (
    '<html><head><META NAME="ROBOTS" CONTENT="NOINDEX"></head></html>'
)
HTML_NOINDEX_REVERSED = (
    '<html><head><meta content="noindex" name="robots"></head></html>'
)
HTML_DESCRIPTION_MENTIONS_NOINDEX = (
    '<html><head><meta name="description" content="we are not noindex"></head></html>'
)


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    with block_sockets():
        yield


def _settings(**overrides: object) -> dict:
    base: dict = {
        "geo": "tier1",
        "vertical": "standard",
        "currency": "USD",
        "monotonicity": True,
        "horizon": 12,
        "tariff_targets": {
            "starter": "500", "standard": "550.00", "growth": "600.00", "scale": "638.5",
        },
    }
    base.update(overrides)
    return base


def _plan_urls(plan: dict) -> set[str]:
    return {row["url"] for row in plan["first_month"]["standard"]["rows"]}


class _ConcurrentPageTransport:
    """Opt-in fixture wrapper that proves the eight-request ceiling."""

    supports_concurrent_fetches = True

    def __init__(self, pages: dict[str, str], first_wave: int) -> None:
        self.base = FakeTransport(pages)
        self._barrier = Barrier(first_wave)
        self._first_wave = first_wave
        self._base_lock = Lock()
        self._state_lock = Lock()
        self.active = 0
        self.max_active = 0
        self.entered = 0

    def fetch(self, url: str) -> Any:
        with self._state_lock:
            self.active += 1
            self.entered += 1
            wait_at_barrier = self.entered <= self._first_wave
            self.max_active = max(self.max_active, self.active)
        try:
            if wait_at_barrier:
                self._barrier.wait(timeout=3)
            with self._base_lock:
                return self.base.fetch(url)
        finally:
            with self._state_lock:
                self.active -= 1


class _OverlapPageTransport:
    """Hold owned HTTP until the main thread reaches classification."""

    supports_concurrent_fetches = True

    def __init__(self) -> None:
        self.started = Event()
        self.release = Event()

    def fetch(self, url: str) -> PageResponse:
        self.started.set()
        if not self.release.wait(timeout=3):
            raise AssertionError("classification never overlapped page checks")
        return PageResponse(status_code=200, body=HTML_OK, url=url)


def test_noindex_meta_is_not_indexable() -> None:
    transport = FakeTransport(
        {
            FOO: HTML_NOINDEX,
            BAR: HTML_NOINDEX_UPPER,
            BAZ: HTML_NOINDEX_REVERSED,
            QUX: {
                "status_code": 200,
                "headers": {"X-Robots-Tag": "NoIndex"},
                "body": HTML_OK,
            },
            HOME: HTML_DESCRIPTION_MENTIONS_NOINDEX,
        }
    )
    rows = {row["url"]: row for row in check_pages((HOME, FOO, BAR, BAZ, QUX), transport)}
    assert rows[FOO]["indexable"] is False
    assert rows[BAR]["indexable"] is False
    assert rows[BAZ]["indexable"] is False
    assert rows[QUX]["indexable"] is False
    assert rows[HOME]["indexable"] is True
    assert rows[HOME]["response_code"] == 200
    assert rows[HOME]["has_redirect"] is False


def test_301_and_final_url_are_redirects() -> None:
    transport = FakeTransport(
        {
            FOO: {
                "status_code": 301,
                "headers": {"Location": "https://example.com/other"},
                "body": "",
            },
            BAR: {
                "status_code": 200,
                "body": HTML_OK,
                "final_url": "https://example.com/bar-final",
            },
            BAZ: HTML_OK,
        }
    )
    rows = {row["url"]: row for row in check_pages((FOO, BAR, BAZ), transport)}
    assert rows[FOO]["has_redirect"] is True
    assert rows[FOO]["response_code"] == 301
    assert rows[FOO]["redirect_target"] == "https://example.com/other"
    assert rows[BAR]["has_redirect"] is True
    assert rows[BAR]["response_code"] == 200
    assert rows[BAR]["redirect_target"] == "https://example.com/bar-final"
    assert rows[BAZ]["has_redirect"] is False
    assert rows[BAZ]["indexable"] is True
    assert rows[BAZ]["response_code"] == 200


def test_200_indexable_passed_and_failures_excluded_from_plan() -> None:
    checks = check_pages(
        VISIBLE_URLS,
        FakeTransport(
            {
                HOME: HTML_OK,
                FOO: HTML_OK,
                BAR: HTML_NOINDEX,
                BAZ: {
                    "status_code": 301,
                    "headers": {"Location": "/gone"},
                    "body": "",
                },
                QUX: HTML_OK,
                "https://example.com/top": HTML_OK,
            }
        ),
        now=CHECKED_AT,
    )
    by_url = {row["url"]: row for row in checks}
    assert by_url[HOME]["response_code"] == 200
    assert by_url[HOME]["indexable"] is True
    assert by_url[HOME]["has_redirect"] is False
    assert by_url[HOME]["checked_at"] == CHECKED_STAMP
    assert by_url[BAR]["indexable"] is False
    assert by_url[BAZ]["has_redirect"] is True

    plan = build_plan(
        _raw(keywords=VISIBLE_KEYWORDS),
        _tariffs(
            {"crowd": 4, "articles": 2, "submits": 10, "regional_directory": 4},
            {"crowd": 8, "articles": 4, "submits": 20, "regional_directory": 8},
            {"crowd": 12, "articles": 6, "submits": 30, "regional_directory": 12},
            {"crowd": 16, "articles": 8, "submits": 40, "regional_directory": 16},
        ),
        page_checks=checks,
        produced_at=STAMP,
    )
    urls = _plan_urls(plan)
    assert BAR not in urls
    assert BAZ not in urls
    assert HOME in urls
    assert FOO in urls
    for row in plan["first_month"]["standard"]["rows"]:
        if row["url"] in {HOME, FOO}:
            assert row["check_status"] == "passed"
            assert row["response_code"] == 200
            assert row["indexable"] is True
            assert row["has_redirect"] is False


def test_pipeline_default_still_not_checked(tmp_path: Path) -> None:
    result = run_pipeline(
        CLIENT,
        list(RIVALS3),
        _settings(),
        outdir=tmp_path,
        source=FixtureSource(),
    )
    assert result.status is not None
    plan = json.loads((tmp_path / "plan.json").read_text(encoding="utf-8"))
    rows = plan["first_month"]["standard"]["rows"]
    assert rows
    for row in rows:
        assert row["check_status"] == "not_checked"
        assert row["response_code"] is None
        assert row["indexable"] is None
        assert row["has_redirect"] is None
        assert row["checked_at"] is None


def test_pipeline_injected_transport_marks_passed_and_excludes(
    tmp_path: Path,
) -> None:
    transport = FakeTransport(
        {
            HOME_LIVE: HTML_OK,
            WIDGETS: HTML_NOINDEX,
            PRICING: {
                "status_code": 301,
                "headers": {"Location": "https://client.example/new"},
                "body": "",
            },
            GUIDE: HTML_OK,
        }
    )
    result = run_pipeline(
        CLIENT,
        list(RIVALS3),
        _settings(),
        outdir=tmp_path,
        source=FixtureSource(),
        page_checker=PageChecker(transport, now=CHECKED_AT),
    )
    assert result.paths["plan"].is_file()
    plan = json.loads((tmp_path / "plan.json").read_text(encoding="utf-8"))
    urls = _plan_urls(plan)
    assert WIDGETS not in urls
    assert PRICING not in urls
    assert HOME_LIVE in urls
    assert GUIDE in urls
    for row in plan["first_month"]["standard"]["rows"]:
        assert row["check_status"] == "passed"
        assert row["response_code"] == 200
        assert row["indexable"] is True
        assert row["has_redirect"] is False
        assert row["checked_at"] == CHECKED_STAMP


def test_settings_page_transport_is_enough(tmp_path: Path) -> None:
    transport = FakeTransport(
        {
            HOME_LIVE: HTML_OK,
            WIDGETS: HTML_OK,
            PRICING: HTML_OK,
            GUIDE: HTML_OK,
        }
    )
    run_pipeline(
        CLIENT,
        list(RIVALS3),
        _settings(page_transport=transport),
        outdir=tmp_path,
        source=FixtureSource(),
    )
    plan = json.loads((tmp_path / "plan.json").read_text(encoding="utf-8"))
    for row in plan["first_month"]["standard"]["rows"]:
        assert row["check_status"] == "passed"
        assert row["response_code"] == 200


def test_explicit_page_checks_win_over_checker(tmp_path: Path) -> None:
    transport = FakeTransport({HOME_LIVE: HTML_NOINDEX})
    supplied = _checks(HOME_LIVE, WIDGETS, PRICING, GUIDE)
    run_pipeline(
        CLIENT,
        list(RIVALS3),
        _settings(),
        outdir=tmp_path,
        source=FixtureSource(),
        page_checks=supplied,
        page_checker=PageChecker(transport),
    )
    plan = json.loads((tmp_path / "plan.json").read_text(encoding="utf-8"))
    urls = _plan_urls(plan)
    assert HOME_LIVE in urls
    assert WIDGETS in urls


def test_explicit_empty_page_checks_do_not_start_owned_http(tmp_path: Path) -> None:
    class BombTransport:
        supports_concurrent_fetches = True

        def fetch(self, _url: str) -> PageResponse:
            raise AssertionError("explicit page_checks must bypass the transport")

    result = run_pipeline(
        CLIENT,
        list(RIVALS3),
        _settings(),
        outdir=tmp_path,
        source=FixtureSource(),
        page_checks=[],
        page_transport=BombTransport(),
        stop_after="plan",
    )

    assert result.status is ResultStatus.SUCCESS_WITH_WARNINGS
    plan = json.loads((tmp_path / "plan.json").read_text(encoding="utf-8"))
    assert all(
        row["check_status"] == "not_checked"
        for row in plan["first_month"]["standard"]["rows"]
    )


def test_page_session_close_is_idempotent() -> None:
    class RecordingEvent(Event):
        def __init__(self) -> None:
            super().__init__()
            self.set_calls = 0

        def set(self) -> None:
            self.set_calls += 1
            super().set()

    class FinishedFuture:
        def __init__(self) -> None:
            self.cancel_calls = 0
            self.result_calls = 0

        def cancel(self) -> bool:
            self.cancel_calls += 1
            return False

        def done(self) -> bool:
            return True

        def cancelled(self) -> bool:
            return False

        def result(self) -> None:
            self.result_calls += 1
            raise RuntimeError("background failure")

    class RecordingExecutor:
        def __init__(self) -> None:
            self.shutdown_calls = 0

        def shutdown(self, **_kwargs: Any) -> None:
            self.shutdown_calls += 1

    executor = RecordingExecutor()
    future = FinishedFuture()
    event = RecordingEvent()
    session = PageCheckSession(
        deadline=RunDeadline(),
        executor_factory=lambda **_kwargs: executor,
        event_factory=lambda: event,
        cancellation_context=pipeline_runner._concurrent_cancellation,
        submit_with_context=lambda *_args, **_kwargs: future,
        maybe_check_pages=lambda *_args, **_kwargs: None,
    )
    session.start({}, _settings())  # type: ignore[arg-type]

    session.close()
    session.close()

    assert event.set_calls == 1
    assert future.cancel_calls == 1
    assert future.result_calls == 1
    assert executor.shutdown_calls == 1


def test_owned_page_session_respects_stage_plan_resume_and_force(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class ConcurrentMarker:
        supports_concurrent_fetches = True

    calls: list[str] = []

    def record_wave(*_args: Any, **_kwargs: Any) -> None:
        calls.append("page-check")

    marker = ConcurrentMarker()
    monkeypatch.setattr(pipeline_runner, "maybe_check_pages", record_wave)

    stopped = run_pipeline(
        CLIENT,
        list(RIVALS3),
        _settings(),
        outdir=tmp_path / "stopped",
        source=FixtureSource(),
        page_transport=marker,
        stop_after="forecast",
    )
    assert stopped.status is not ResultStatus.FAILED
    assert "plan" not in stopped.ran
    assert calls == []

    run_dir = tmp_path / "resume"
    first = run_pipeline(
        CLIENT,
        list(RIVALS3),
        _settings(),
        outdir=run_dir,
        source=FixtureSource(),
        page_transport=marker,
    )
    assert first.status is not ResultStatus.FAILED
    assert calls == ["page-check"]

    resumed = run_pipeline(
        CLIENT,
        list(RIVALS3),
        _settings(),
        outdir=run_dir,
        source=FixtureSource(),
        page_transport=marker,
    )
    assert resumed.ran == ()
    assert calls == ["page-check"]

    forced = run_pipeline(
        CLIENT,
        list(RIVALS3),
        _settings(),
        outdir=run_dir,
        source=FixtureSource(),
        page_transport=marker,
        force_from="plan",
    )
    assert forced.ran == ("plan", "report")
    assert calls == ["page-check", "page-check"]


def test_owned_page_session_resolves_page_function_after_collect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class ConcurrentBomb:
        supports_concurrent_fetches = True

        def fetch(self, _url: str) -> PageResponse:
            raise AssertionError("replacement page function was not used")

    calls: list[str] = []
    original_collect = pipeline_runner.run_collect

    def replacement(*_args: Any, **_kwargs: Any) -> None:
        calls.append("replacement")

    def collect_then_swap(**kwargs: Any) -> tuple[dict[str, Any] | None, str | None]:
        result = original_collect(**kwargs)
        monkeypatch.setattr(pipeline_runner, "maybe_check_pages", replacement)
        return result

    monkeypatch.setattr(pipeline_runner, "run_collect", collect_then_swap)
    result = run_pipeline(
        CLIENT,
        list(RIVALS3),
        _settings(),
        outdir=tmp_path,
        source=FixtureSource(),
        page_transport=ConcurrentBomb(),
        stop_after="plan",
    )

    assert result.status is not ResultStatus.FAILED
    assert calls == ["replacement"]


def test_owned_page_session_resolves_event_factory_after_collect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class ConcurrentMarker:
        supports_concurrent_fetches = True

    class ReplacementEvent(Event):
        created = 0

        def __init__(self) -> None:
            super().__init__()
            type(self).created += 1

    original_collect = pipeline_runner.run_collect

    def collect_then_swap(**kwargs: Any) -> tuple[dict[str, Any] | None, str | None]:
        result = original_collect(**kwargs)
        monkeypatch.setattr(pipeline_runner, "_Event", ReplacementEvent)
        return result

    monkeypatch.setattr(pipeline_runner, "maybe_check_pages", lambda *_args: None)
    monkeypatch.setattr(pipeline_runner, "run_collect", collect_then_swap)
    result = run_pipeline(
        CLIENT,
        list(RIVALS3),
        _settings(),
        outdir=tmp_path,
        source=FixtureSource(),
        page_transport=ConcurrentMarker(),
        stop_after="plan",
    )

    assert result.status is not ResultStatus.FAILED
    assert ReplacementEvent.created == 1


def test_page_checker_without_transport_stays_not_checked() -> None:
    assert PageChecker().check_pages([HOME]) is None
    assert resolve_page_checker(None, None) is None


def test_fake_transport_default_is_404() -> None:
    rows = check_pages(["https://missing.example/"], FakeTransport())
    assert rows[0]["response_code"] == 404
    assert rows[0]["indexable"] is True
    assert rows[0]["has_redirect"] is False


def test_page_response_object_roundtrip() -> None:
    transport = FakeTransport(
        {FOO: PageResponse(status_code=200, body=HTML_OK, headers={})}
    )
    rows = check_pages([FOO], transport, now=CHECKED_AT)
    assert rows == [
        {
            "url": FOO,
            "response_code": 200,
            "indexable": True,
            "has_redirect": False,
            "checked_at": CHECKED_STAMP,
            "redirect_target": None,
        }
    ]


def test_parallel_owned_page_checks_are_ordered_and_capped_at_eight() -> None:
    urls = [f"https://client.example/page-{index}" for index in range(9)]
    transport = _ConcurrentPageTransport(
        {url: HTML_OK for url in urls},
        first_wave=8,
    )

    rows = check_pages(urls, transport, now=CHECKED_AT)

    assert [row["url"] for row in rows] == urls
    assert all(row["response_code"] == 200 for row in rows)
    assert all(row["checked_at"] == CHECKED_STAMP for row in rows)
    assert transport.max_active == 8


def test_owned_page_checks_overlap_post_collection_stages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _OverlapPageTransport()
    original = pipeline_runner.run_classify

    def classify_after_page_start(*args: Any, **kwargs: Any) -> dict[str, Any]:
        assert transport.started.wait(timeout=3)
        transport.release.set()
        return original(*args, **kwargs)

    monkeypatch.setattr(pipeline_runner, "run_classify", classify_after_page_start)
    try:
        result = pipeline_runner.run_pipeline(
            CLIENT,
            list(RIVALS3),
            _settings(),
            outdir=tmp_path,
            source=FixtureSource(),
            page_transport=transport,
        )
    finally:
        transport.release.set()

    assert result.status is not ResultStatus.FAILED
    assert "classify" in result.ran
    assert "plan" in result.ran
    plan = json.loads((tmp_path / "plan.json").read_text(encoding="utf-8"))
    assert all(
        row["check_status"] == "passed"
        for row in plan["first_month"]["standard"]["rows"]
    )


def test_early_page_wave_stops_queued_fetches_after_upstream_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed analysis cancels an early owned-HTTP wave before its queue runs."""

    class AbortEvent(Event):
        current: "AbortEvent | None" = None
        release: Event | None = None

        def __init__(self) -> None:
            super().__init__()
            type(self).current = self

        def set(self) -> None:
            super().set()
            if type(self).release is not None:
                type(self).release.set()

    class HeldTransport:
        supports_concurrent_fetches = True

        def __init__(self) -> None:
            self.first_fetch = Event()
            self.release = Event()
            self.first_wave = Barrier(8)
            self.lock = Lock()
            self.calls: list[str] = []
            self.calls_after_abort: list[str] = []

        def fetch(self, url: str) -> PageResponse:
            with self.lock:
                self.calls.append(url)
                abort = AbortEvent.current
                if abort is not None and abort.is_set():
                    self.calls_after_abort.append(url)
            self.first_wave.wait(timeout=3)
            self.first_fetch.set()
            assert self.release.wait(timeout=3), "runner did not cancel page work"
            return PageResponse(status_code=200, body=HTML_OK, url=url)

    transport = HeldTransport()
    AbortEvent.release = transport.release
    def fail_after_first_page_fetch(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        assert transport.first_fetch.wait(timeout=3)
        raise ZeroCompetitorMeanError("url_traffic", 0.0)

    monkeypatch.setattr(pipeline_runner, "_Event", AbortEvent)
    monkeypatch.setattr(pipeline_runner, "run_analyze", fail_after_first_page_fetch)
    monkeypatch.setattr(
        "linkscope.modules.pagecheck.candidate_page_urls",
        lambda *_args, **_kwargs: [
            f"https://client.example/queued-{index}" for index in range(10)
        ],
    )
    result = pipeline_runner.run_pipeline(
        CLIENT,
        list(RIVALS3),
        _settings(),
        outdir=tmp_path,
        source=FixtureSource(),
        page_transport=transport,
    )

    assert result.status is ResultStatus.FAILED
    assert result.failure is FailureSituation.ZERO_COMPETITOR_MEAN
    assert len(transport.calls) == 8
    assert transport.calls_after_abort == []
    assert not (tmp_path / "plan.json").exists()
    assert not (tmp_path / "report.xlsx").exists()
    assert not any(
        thread.name.startswith(("page-check", "pipeline-page-session"))
        for thread in threading.enumerate()
    )
