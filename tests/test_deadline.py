# -*- coding: utf-8 -*-
"""Global and source wall-clock deadlines, entirely offline."""

from __future__ import annotations

import inspect
import json
import socket
import threading
from pathlib import Path
from typing import Any

import pytest

import linkscope.fetch as fetch_module
import linkscope.pipeline.deadline as deadline_module
import linkscope.pipeline.runner as runner_module
from linkscope.fetch import PageResponse, fetch_with_retry
from linkscope.pipeline.deadline import (
    DeadlineExceeded,
    RunDeadline,
    activate_run_deadline,
    local_deadline,
)
from linkscope.pipeline.io import write_json_atomic
from linkscope.pipeline.runner import run_pipeline
from linkscope.pipeline.status import ResultStatus
from linkscope.sources.ahrefs import AhrefsSource
from linkscope.sources.base import SourceTimeout
from linkscope.sources.base import SourceHttpError


class Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(float(seconds))
        self.advance(seconds)


@pytest.fixture(autouse=True)
def _block_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    def deny(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("deadline tests must not open sockets")

    monkeypatch.setattr(socket, "create_connection", deny)


def test_run_and_named_local_deadlines_use_one_monotonic_clock() -> None:
    clock = Clock()
    deadline = RunDeadline(duration=300, clock=clock)
    with activate_run_deadline(deadline):
        with local_deadline("rdap", 20):
            clock.advance(19)
            deadline_module.current_deadline().check("rdap:last-second")  # type: ignore[union-attr]
        clock.advance(2)
        with local_deadline("rdap", 20):
            with pytest.raises(DeadlineExceeded) as caught:
                deadline_module.current_deadline().check("rdap:expired")  # type: ignore[union-attr]
    assert caught.value.scope == "rdap"
    assert caught.value.global_expired is False

    clock.advance(279)
    with pytest.raises(DeadlineExceeded) as caught:
        deadline.check("run:expired")
    assert caught.value.scope == "run"
    assert caught.value.global_expired is True


def test_public_runner_signature_does_not_expose_deadline_injection() -> None:
    signature = inspect.signature(run_pipeline)
    assert "_deadline" not in signature.parameters
    assert signature.parameters["outdir"].kind is inspect.Parameter.KEYWORD_ONLY


def test_runner_rejects_and_removes_stage_output_finished_after_300s(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock()
    monkeypatch.setattr(deadline_module.time, "monotonic", clock)
    monkeypatch.setattr(runner_module, "RunDeadline", lambda: RunDeadline(duration=300, clock=clock))

    def late_collect(**kwargs: Any) -> tuple[dict[str, Any], None]:
        document = {
            "schema_version": "1.0",
            "run_id": kwargs["run_id"],
            "client": {"domain": kwargs["domain"]},
            "competitors": [
                {"domain": "a.test"},
                {"domain": "b.test"},
                {"domain": "c.test"},
            ],
            "diagnostics": [],
        }
        write_json_atomic(kwargs["dest"], document)
        clock.advance(301)
        return document, None

    monkeypatch.setattr(runner_module, "run_collect", late_collect)
    result = run_pipeline(
        "client.example",
        ["a.test", "b.test", "c.test"],
        {"geo": "tier1", "vertical": "standard", "currency": "USD"},
        outdir=tmp_path,
        stop_after="collect",
    )

    assert result.status is ResultStatus.FAILED
    assert result.generation_passed is False
    assert result.ran == ()
    assert result.error == "run deadline exceeded at collect:after-stage"
    assert not (tmp_path / "raw.json").exists()
    assert (tmp_path / "run.json").exists()


def test_early_page_future_deadline_is_named_and_fully_joined(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class ConcurrentMarker:
        supports_concurrent_fetches = True

    def expired_page_wave(*_args: Any, **_kwargs: Any) -> None:
        raise DeadlineExceeded(
            "own_http",
            "page-check:test",
            global_expired=False,
        )

    monkeypatch.setattr(runner_module, "maybe_check_pages", expired_page_wave)
    result = run_pipeline(
        "client.example",
        ["a.test", "b.test", "c.test"],
        {"geo": "tier1", "vertical": "standard", "currency": "USD"},
        outdir=tmp_path,
        source="fixture",
        page_transport=ConcurrentMarker(),
    )

    assert result.status is ResultStatus.FAILED
    assert result.error == "own_http deadline exceeded at page-check:test"
    summary = json.loads((tmp_path / "run.json").read_text(encoding="utf-8"))
    assert summary["status"] == "FAILED"
    assert summary["error"] == result.error
    assert not (tmp_path / "plan.json").exists()
    assert not (tmp_path / "report.xlsx").exists()
    assert not any(
        thread.name.startswith("pipeline-page-session")
        for thread in threading.enumerate()
    )


class AhrefsResponse:
    status_code = 429
    retry_after = 999.0
    headers = {"Retry-After": "999"}

    def json(self) -> dict[str, Any]:
        return {"error": "slow down"}


class RecordingAhrefsTransport:
    def __init__(self, outcome: Any) -> None:
        self.outcome = outcome
        self.timeouts: list[float | None] = []
        self.calls = 0

    def request(self, *_args: Any, timeout: float | None = None, **_kwargs: Any) -> Any:
        self.calls += 1
        self.timeouts.append(timeout)
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


class UnauthorizedAhrefsResponse:
    status_code = 401
    retry_after = None
    headers: dict[str, str] = {}

    def json(self) -> dict[str, str]:
        return {"error": "offline unauthorized"}


def test_ahrefs_clamps_timeout_and_oversized_retry_after_to_local_budget() -> None:
    clock = Clock()
    transport = RecordingAhrefsTransport(AhrefsResponse())
    source = AhrefsSource(
        transport,
        "offline-test-key",
        timeout=20,
        retries=2,
        report_budget=10,
        clock=clock,
        sleep=clock.sleep,
    )

    with pytest.raises(SourceTimeout, match="retry wait"):
        source.domain_rating("example.test")

    assert transport.calls == 1
    assert transport.timeouts == [10.0]
    assert clock.sleeps == [10.0]


def test_ahrefs_per_call_timeout_is_also_clamped_by_global_deadline() -> None:
    clock = Clock()
    transport = RecordingAhrefsTransport(UnauthorizedAhrefsResponse())
    source = AhrefsSource(
        transport,
        "offline-test-key",
        timeout=20,
        report_budget=140,
        clock=clock,
        sleep=clock.sleep,
    )
    deadline = RunDeadline(duration=5, clock=clock)
    with activate_run_deadline(deadline):
        with pytest.raises(SourceHttpError) as caught:
            source.domain_rating("example.test")

    assert caught.value.status_code == 401
    assert transport.calls == 1
    assert transport.timeouts == [5.0]


def test_ahrefs_retries_connection_error_but_not_programmer_error() -> None:
    clock = Clock()
    network = RecordingAhrefsTransport(ConnectionError("offline reset"))
    source = AhrefsSource(
        network,
        "offline-test-key",
        retries=1,
        retry_pauses=(2,),
        clock=clock,
        sleep=clock.sleep,
    )
    with pytest.raises(SourceTimeout, match="offline reset"):
        source.domain_rating("example.test")
    assert network.calls == 2
    assert clock.sleeps == [2.0]

    programmer = RecordingAhrefsTransport(ValueError("bad adapter"))
    source = AhrefsSource(programmer, "offline-test-key", retries=2)
    with pytest.raises(ValueError, match="bad adapter"):
        source.domain_rating("example.test")
    assert programmer.calls == 1

    local_file = RecordingAhrefsTransport(FileNotFoundError("missing fixture"))
    source = AhrefsSource(local_file, "offline-test-key", retries=2)
    with pytest.raises(FileNotFoundError, match="missing fixture"):
        source.domain_rating("example.test")
    assert local_file.calls == 1


class SequenceFetchTransport:
    def __init__(self, outcomes: list[Any]) -> None:
        self.outcomes = list(outcomes)
        self.calls = 0

    def fetch(self, _url: str) -> Any:
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def test_aux_retry_honours_retry_after_and_does_not_retry_programmer_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock()
    monkeypatch.setattr(fetch_module.time, "sleep", clock.sleep)
    retry = SequenceFetchTransport(
        [
            PageResponse(status_code=429, headers={"Retry-After": "3"}),
            PageResponse(status_code=200, body="ok"),
        ]
    )
    deadline = RunDeadline(duration=300, clock=clock)
    with activate_run_deadline(deadline), local_deadline("own_http", 40):
        result = fetch_with_retry(
            retry,
            "https://example.test",
            retries=1,
            pause_seconds=1,
        )
    assert result is not None and result.status_code == 200
    assert retry.calls == 2
    assert clock.sleeps == [3.0]

    programmer = SequenceFetchTransport([ValueError("bad parser")])
    assert fetch_with_retry(programmer, "https://example.test", retries=3) is None
    assert programmer.calls == 1

    local_file = SequenceFetchTransport([FileNotFoundError("missing fixture")])
    assert fetch_with_retry(local_file, "https://example.test", retries=3) is None
    assert local_file.calls == 1


def test_aux_global_expiry_propagates_instead_of_becoming_missing_data() -> None:
    clock = Clock()

    class LateTransport:
        def fetch(self, _url: str) -> PageResponse:
            clock.advance(301)
            return PageResponse(status_code=200, body="late")

    deadline = RunDeadline(duration=300, clock=clock)
    with activate_run_deadline(deadline), local_deadline("own_http", 40):
        with pytest.raises(DeadlineExceeded) as caught:
            fetch_with_retry(LateTransport(), "https://example.test")
    assert caught.value.global_expired is True


def test_injected_legacy_http_client_keeps_get_url_contract() -> None:
    class LegacyResponse:
        status_code = 200
        headers: dict[str, str] = {}
        text = "offline"
        url = "https://example.test"

    class LegacyClient:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def get(self, url: str) -> LegacyResponse:
            self.calls.append(url)
            return LegacyResponse()

    client = LegacyClient()
    transport = fetch_module.HttpxTransport(client=client)
    deadline = RunDeadline(duration=300)
    with activate_run_deadline(deadline):
        response = fetch_with_retry(transport, "https://example.test")

    assert response is not None and response.status_code == 200
    assert client.calls == ["https://example.test"]


def test_deadline_failure_removes_all_planned_outputs_and_hides_old_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = run_pipeline(
        "client.example",
        ["a.test", "b.test", "c.test"],
        {"geo": "tier1", "vertical": "standard", "currency": "USD"},
        outdir=tmp_path,
        source="fixture",
    )
    assert first.provisional_report_path is not None
    assert first.report_path is None

    clock = Clock()
    monkeypatch.setattr(deadline_module.time, "monotonic", clock)
    monkeypatch.setattr(runner_module, "RunDeadline", lambda: RunDeadline(duration=300, clock=clock))

    def late_classify(**kwargs: Any) -> dict[str, Any]:
        document = {
            "schema_version": "1.0",
            "run_id": kwargs["run_id"],
            "donors": [],
            "diagnostics": [],
        }
        write_json_atomic(kwargs["dest"], document)
        clock.advance(301)
        return document

    monkeypatch.setattr(runner_module, "run_classify", late_classify)
    second = run_pipeline(
        "client.example",
        ["a.test", "b.test", "c.test"],
        {"geo": "tier1", "vertical": "standard", "currency": "USD"},
        outdir=tmp_path,
        source="fixture",
        force_from="classify",
    )

    assert second.status is ResultStatus.FAILED
    assert second.report_path is None
    assert second.provisional_report_path is None
    assert (tmp_path / "raw.json").is_file()
    for name in (
        "classified.json",
        "analysis.json",
        "tariffs.json",
        "forecast.json",
        "plan.json",
        "report.xlsx",
    ):
        assert not (tmp_path / name).exists()


def test_nested_run_deadline_context_cannot_leak_into_outer_source() -> None:
    clock = Clock()
    transport = RecordingAhrefsTransport(UnauthorizedAhrefsResponse())
    source = AhrefsSource(
        transport,
        "offline-test-key",
        timeout=20,
        report_budget=1_000,
        clock=clock,
        sleep=clock.sleep,
    )
    outer = RunDeadline(duration=300, clock=clock)
    inner = RunDeadline(duration=300, clock=clock)

    with activate_run_deadline(outer):
        clock.advance(290)
        with activate_run_deadline(inner):
            with pytest.raises(SourceHttpError):
                source.domain_rating("inner.test")
        clock.advance(20)
        with pytest.raises(SourceTimeout, match="run deadline exceeded"):
            source.domain_rating("outer.test")

    assert transport.calls == 1


def test_reused_ahrefs_source_gets_a_fresh_local_budget_per_run() -> None:
    clock = Clock()
    transport = RecordingAhrefsTransport(UnauthorizedAhrefsResponse())
    source = AhrefsSource(
        transport,
        "offline-test-key",
        timeout=20,
        report_budget=140,
        clock=clock,
        sleep=clock.sleep,
    )

    with activate_run_deadline(RunDeadline(duration=300, clock=clock)):
        with pytest.raises(SourceHttpError):
            source.domain_rating("first.test")
    clock.advance(141)
    with activate_run_deadline(RunDeadline(duration=300, clock=clock)):
        with pytest.raises(SourceHttpError):
            source.domain_rating("second.test")

    assert transport.calls == 2


def test_late_report_keeps_completed_upstream_resume_artifacts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock()
    monkeypatch.setattr(deadline_module.time, "monotonic", clock)
    monkeypatch.setattr(runner_module, "RunDeadline", lambda: RunDeadline(duration=300, clock=clock))
    original = runner_module.run_report

    def late_report(**kwargs: Any) -> None:
        original(**kwargs)
        clock.advance(301)

    monkeypatch.setattr(runner_module, "run_report", late_report)
    result = run_pipeline(
        "client.example",
        ["a.test", "b.test", "c.test"],
        {
            "geo": "tier1",
            "vertical": "standard",
            "currency": "USD",
            "tariff_targets": {
                "starter": "500", "standard": "550.00", "growth": "600.00", "scale": "638.5",
            },
        },
        outdir=tmp_path,
        source="fixture",
    )

    assert result.status is ResultStatus.FAILED
    assert result.ran == (
        "collect",
        "classify",
        "analyze",
        "tariffs",
        "forecast",
        "plan",
    )
    assert result.report_path is None
    assert result.provisional_report_path is None
    for name in (
        "raw.json",
        "classified.json",
        "analysis.json",
        "tariffs.json",
        "forecast.json",
        "plan.json",
    ):
        assert (tmp_path / name).is_file()
    assert not (tmp_path / "report.xlsx").exists()


def test_final_run_summary_crossing_exact_deadline_is_rewritten_failed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock()
    monkeypatch.setattr(deadline_module.time, "monotonic", clock)
    monkeypatch.setattr(runner_module, "RunDeadline", lambda: RunDeadline(duration=300, clock=clock))
    original = runner_module.write_json_atomic
    advanced = False

    def late_summary(path: Path, document: dict[str, Any]) -> None:
        nonlocal advanced
        original(path, document)
        if path.name == "run.json" and not advanced:
            advanced = True
            clock.advance(300)

    monkeypatch.setattr(runner_module, "write_json_atomic", late_summary)
    result = run_pipeline(
        "client.example",
        ["a.test", "b.test", "c.test"],
        {"geo": "tier1", "vertical": "standard", "currency": "USD"},
        outdir=tmp_path,
        source="fixture",
        stop_after="collect",
    )

    assert result.status is ResultStatus.FAILED
    assert result.generation_passed is False
    assert result.report_path is None
    assert result.provisional_report_path is None
    assert result.error == "run deadline exceeded at run:after-finish-write"


def test_late_final_summary_deletes_only_new_workbook(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock()
    monkeypatch.setattr(deadline_module.time, "monotonic", clock)
    monkeypatch.setattr(runner_module, "RunDeadline", lambda: RunDeadline(duration=300, clock=clock))
    original = runner_module.write_json_atomic
    advanced = False

    def late_summary(path: Path, document: dict[str, Any]) -> None:
        nonlocal advanced
        original(path, document)
        if path.name == "run.json" and not advanced:
            advanced = True
            clock.advance(300)

    monkeypatch.setattr(runner_module, "write_json_atomic", late_summary)
    result = run_pipeline(
        "client.example",
        ["a.test", "b.test", "c.test"],
        {"geo": "tier1", "vertical": "standard", "currency": "USD"},
        outdir=tmp_path,
        source="fixture",
    )

    assert result.status is ResultStatus.FAILED
    assert result.report_path is None
    assert result.provisional_report_path is None
    assert "report" not in result.documents
    for name in (
        "raw.json",
        "classified.json",
        "analysis.json",
        "tariffs.json",
        "forecast.json",
        "plan.json",
    ):
        assert (tmp_path / name).is_file()
    assert not (tmp_path / "report.xlsx").exists()
