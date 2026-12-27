# -*- coding: utf-8 -*-
"""Fail-closed publication tests for the current invocation's run summary."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterator

import pytest

from linkscope.pipeline import deadline as deadline_module
from linkscope.pipeline import runner as runner_module
from linkscope.pipeline.report_binding import REPORT_BINDING_NAME, is_valid_bound_report
from linkscope.pipeline.status import ResultStatus
from tests.offline_ahrefs import block_sockets
from tests.test_pipeline import _run

pytestmark = pytest.mark.e2e

SUMMARY_KEY_ORDER = (
    "run_id",
    "status",
    "generation_passed",
    "ran",
    "skipped",
    "diagnostics",
    "failure",
    "error",
    "operator_message",
    "paths",
    "report",
    "provisional_report",
    "delivery_level",
    "withheld_reasons",
    "log",
)


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    with block_sockets():
        yield


class _Clock:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def _finite_run_deadline(monkeypatch: pytest.MonkeyPatch, clock: _Clock) -> None:
    """Inject the finite control required by these publication-expiry scenarios."""
    monkeypatch.setattr(deadline_module.time, "monotonic", clock)
    monkeypatch.setattr(
        runner_module, "RunDeadline",
        lambda: deadline_module.RunDeadline(duration=300.0, clock=clock),
    )


def _fail_run_summary(path: Path, _document: dict[str, Any]) -> None:
    if path.name == "run.json":
        raise OSError("injected run summary publication failure")
    raise AssertionError(f"unexpected runner-owned write: {path}")


def _assert_failed_without_report(result: runner_module.PipelineResult) -> None:
    assert result.status is ResultStatus.FAILED
    assert result.generation_passed is False
    assert result.report_path is None
    assert result.provisional_report_path is None
    assert "report" not in result.documents
    assert result.withheld_reasons == ("RUN_FAILED",)


def test_successful_run_summary_keeps_canonical_bytes_and_key_order(
    tmp_path: Path,
) -> None:
    result = _run(tmp_path)
    saved_bytes = (tmp_path / "run.json").read_bytes()
    saved = json.loads(saved_bytes)

    assert result.status is not ResultStatus.FAILED
    assert tuple(saved) == SUMMARY_KEY_ORDER
    expected_bytes = (
        json.dumps(saved, ensure_ascii=False, indent=2, default=str) + "\n"
    ).encode("utf-8")
    assert saved_bytes == expected_bytes
    assert saved["run_id"] == result.run_id
    assert saved["status"] == result.status.value
    assert saved["provisional_report"] == str(result.provisional_report_path)


def test_fresh_report_is_aborted_when_first_run_summary_write_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runner_module, "write_json_atomic", _fail_run_summary)

    result = _run(tmp_path)

    _assert_failed_without_report(result)
    assert "report" in result.ran
    assert result.run_id
    assert result.error == (
        "run.json publication failed: "
        "injected run summary publication failure"
    )
    assert not (tmp_path / "run.json").exists()
    assert not (tmp_path / "run.json.tmp").exists()
    assert not (tmp_path / "report.xlsx").exists()
    assert not (tmp_path / REPORT_BINDING_NAME).exists()


def test_idle_resume_preserves_prior_summary_and_bundle_on_current_write_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prior = _run(tmp_path)
    prior_summary_path = tmp_path / "run.json"
    report_path = tmp_path / "report.xlsx"
    binding_path = tmp_path / REPORT_BINDING_NAME
    prior_summary_bytes = prior_summary_path.read_bytes()
    prior_report_bytes = report_path.read_bytes()
    prior_binding_bytes = binding_path.read_bytes()
    prior_summary = json.loads(prior_summary_bytes)
    assert prior_summary["run_id"] == prior.run_id
    assert prior_summary["status"] == prior.status.value
    assert is_valid_bound_report(report_path)

    monkeypatch.setattr(runner_module, "write_json_atomic", _fail_run_summary)
    current = _run(tmp_path)

    _assert_failed_without_report(current)
    assert current.run_id != prior.run_id
    assert current.ran == ()
    assert current.skipped[-1] == "report"
    assert current.error == (
        "run.json publication failed: "
        "injected run summary publication failure"
    )
    assert prior_summary_path.read_bytes() == prior_summary_bytes
    saved_summary = json.loads(prior_summary_path.read_text(encoding="utf-8"))
    assert saved_summary["run_id"] == prior.run_id
    assert saved_summary["status"] == prior.status.value
    assert report_path.read_bytes() == prior_report_bytes
    assert binding_path.read_bytes() == prior_binding_bytes
    assert is_valid_bound_report(report_path)


def test_same_run_id_summary_is_invalidated_on_first_write_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixed_run_id = "current-run-id"
    seeded = _run(tmp_path, run_id=fixed_run_id)
    summary_path = tmp_path / "run.json"
    report_path = tmp_path / "report.xlsx"
    binding_path = tmp_path / REPORT_BINDING_NAME
    report_bytes = report_path.read_bytes()
    binding_bytes = binding_path.read_bytes()
    assert seeded.run_id == fixed_run_id
    assert json.loads(summary_path.read_text(encoding="utf-8"))["run_id"] == (
        fixed_run_id
    )

    monkeypatch.setattr(runner_module, "write_json_atomic", _fail_run_summary)
    current = _run(tmp_path, run_id=fixed_run_id)

    _assert_failed_without_report(current)
    assert current.run_id == fixed_run_id
    assert current.ran == ()
    assert current.skipped[-1] == "report"
    assert not summary_path.exists()
    assert report_path.read_bytes() == report_bytes
    assert binding_path.read_bytes() == binding_bytes
    assert is_valid_bound_report(report_path)


def test_idle_resume_before_finish_deadline_preserves_prior_bundle_on_write_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prior = _run(tmp_path)
    summary_path = tmp_path / "run.json"
    report_path = tmp_path / "report.xlsx"
    binding_path = tmp_path / REPORT_BINDING_NAME
    prior_summary_bytes = summary_path.read_bytes()
    prior_report_bytes = report_path.read_bytes()
    prior_binding_bytes = binding_path.read_bytes()

    clock = _Clock()
    _finite_run_deadline(monkeypatch, clock)
    original_finish = runner_module._finish

    def expire_then_finish(**kwargs: Any) -> runner_module.PipelineResult:
        clock.advance(300)
        return original_finish(**kwargs)

    monkeypatch.setattr(runner_module, "_finish", expire_then_finish)
    monkeypatch.setattr(runner_module, "write_json_atomic", _fail_run_summary)

    current = _run(tmp_path)

    _assert_failed_without_report(current)
    assert current.run_id != prior.run_id
    assert current.ran == ()
    assert current.skipped[-1] == "report"
    assert current.error == (
        "run deadline exceeded at run:before-finish; "
        "run.json publication failed: injected run summary publication failure"
    )
    assert summary_path.read_bytes() == prior_summary_bytes
    assert report_path.read_bytes() == prior_report_bytes
    assert binding_path.read_bytes() == prior_binding_bytes
    assert is_valid_bound_report(report_path)


def test_idle_resume_late_failed_rewrite_preserves_prior_bundle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prior = _run(tmp_path)
    summary_path = tmp_path / "run.json"
    report_path = tmp_path / "report.xlsx"
    binding_path = tmp_path / REPORT_BINDING_NAME
    prior_report_bytes = report_path.read_bytes()
    prior_binding_bytes = binding_path.read_bytes()

    clock = _Clock()
    _finite_run_deadline(monkeypatch, clock)
    original_write = runner_module.write_json_atomic
    run_writes = 0

    def write_then_fail_rewrite(path: Path, document: dict[str, Any]) -> None:
        nonlocal run_writes
        assert path.name == "run.json"
        run_writes += 1
        if run_writes == 1:
            original_write(path, document)
            assert document["run_id"] != prior.run_id
            assert document["status"] != ResultStatus.FAILED.value
            clock.advance(300)
            return
        raise OSError("injected failed-summary rewrite failure")

    monkeypatch.setattr(
        runner_module,
        "write_json_atomic",
        write_then_fail_rewrite,
    )

    current = _run(tmp_path)

    _assert_failed_without_report(current)
    assert current.run_id != prior.run_id
    assert current.ran == ()
    assert current.skipped[-1] == "report"
    assert run_writes == 2
    assert current.error == (
        "run deadline exceeded at run:after-finish-write; "
        "run.json publication failed: injected failed-summary rewrite failure"
    )
    assert not summary_path.exists()
    assert report_path.read_bytes() == prior_report_bytes
    assert binding_path.read_bytes() == prior_binding_bytes
    assert is_valid_bound_report(report_path)


def test_idle_resume_successful_failed_rewrite_keeps_historical_bundle_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prior = _run(tmp_path)
    summary_path = tmp_path / "run.json"
    report_path = tmp_path / "report.xlsx"
    binding_path = tmp_path / REPORT_BINDING_NAME
    assert is_valid_bound_report(report_path)

    clock = _Clock()
    _finite_run_deadline(monkeypatch, clock)
    original_write = runner_module.write_json_atomic
    run_writes = 0

    def write_late_then_failed(path: Path, document: dict[str, Any]) -> None:
        nonlocal run_writes
        assert path.name == "run.json"
        run_writes += 1
        original_write(path, document)
        if run_writes == 1:
            assert document["status"] != ResultStatus.FAILED.value
            clock.advance(300)
        else:
            assert document["status"] == ResultStatus.FAILED.value

    monkeypatch.setattr(
        runner_module,
        "write_json_atomic",
        write_late_then_failed,
    )

    current = _run(tmp_path)

    _assert_failed_without_report(current)
    assert current.run_id != prior.run_id
    assert current.ran == ()
    assert current.skipped[-1] == "report"
    assert run_writes == 2
    saved = json.loads(summary_path.read_text(encoding="utf-8"))
    assert saved["run_id"] == current.run_id
    assert saved["status"] == ResultStatus.FAILED.value
    assert saved["report"] is None
    assert saved["provisional_report"] is None
    assert not report_path.exists()
    assert not binding_path.exists()


def test_failed_deadline_rewrite_invalidates_current_success_summary_and_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _Clock()
    _finite_run_deadline(monkeypatch, clock)
    original_write = runner_module.write_json_atomic
    run_writes = 0

    def write_then_fail_rewrite(path: Path, document: dict[str, Any]) -> None:
        nonlocal run_writes
        assert path.name == "run.json"
        run_writes += 1
        if run_writes == 1:
            original_write(path, document)
            assert document["run_id"]
            assert document["status"] != ResultStatus.FAILED.value
            clock.advance(300)
            return
        raise OSError("injected failed-summary rewrite failure")

    monkeypatch.setattr(
        runner_module,
        "write_json_atomic",
        write_then_fail_rewrite,
    )

    result = _run(tmp_path)

    _assert_failed_without_report(result)
    assert run_writes == 2
    assert result.error == (
        "run deadline exceeded at run:after-finish-write; "
        "run.json publication failed: injected failed-summary rewrite failure"
    )
    assert not (tmp_path / "run.json").exists()
    assert not (tmp_path / "report.xlsx").exists()
    assert not (tmp_path / REPORT_BINDING_NAME).exists()


def test_late_success_summary_is_invalidated_before_current_report_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _Clock()
    _finite_run_deadline(monkeypatch, clock)
    original_write = runner_module.write_json_atomic
    cleanup_observed = False

    def write_late_success(path: Path, document: dict[str, Any]) -> None:
        assert path.name == "run.json"
        original_write(path, document)
        assert document["status"] != ResultStatus.FAILED.value
        clock.advance(300)

    def crash_at_report_cleanup(_path: Path) -> None:
        nonlocal cleanup_observed
        cleanup_observed = True
        if (tmp_path / "run.json").exists():
            raise AssertionError("current SUCCESS summary survived until cleanup")
        raise RuntimeError("injected crash before report cleanup")

    monkeypatch.setattr(runner_module, "write_json_atomic", write_late_success)
    monkeypatch.setattr(
        runner_module,
        "abort_report_artifacts",
        crash_at_report_cleanup,
    )

    with pytest.raises(RuntimeError, match="injected crash before report cleanup"):
        _run(tmp_path)

    assert cleanup_observed
    assert not (tmp_path / "run.json").exists()
    assert (tmp_path / "report.xlsx").is_file()
    assert (tmp_path / REPORT_BINDING_NAME).is_file()
    assert is_valid_bound_report(tmp_path / "report.xlsx")


def test_before_finish_invalidates_same_run_summary_before_current_report_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixed_run_id = "current-run-id"
    seeded = _run(tmp_path, run_id=fixed_run_id)
    assert seeded.status is not ResultStatus.FAILED
    assert json.loads((tmp_path / "run.json").read_text(encoding="utf-8"))[
        "run_id"
    ] == fixed_run_id

    clock = _Clock()
    _finite_run_deadline(monkeypatch, clock)
    original_finish = runner_module._finish
    cleanup_observed = False

    def expire_then_finish(**kwargs: Any) -> runner_module.PipelineResult:
        clock.advance(300)
        return original_finish(**kwargs)

    def crash_at_report_cleanup(_path: Path) -> None:
        nonlocal cleanup_observed
        cleanup_observed = True
        if (tmp_path / "run.json").exists():
            raise AssertionError("same-run SUCCESS summary survived until cleanup")
        raise RuntimeError("injected before-finish cleanup crash")

    monkeypatch.setattr(runner_module, "_finish", expire_then_finish)
    monkeypatch.setattr(
        runner_module,
        "abort_report_artifacts",
        crash_at_report_cleanup,
    )

    with pytest.raises(RuntimeError, match="injected before-finish cleanup crash"):
        _run(tmp_path, run_id=fixed_run_id, force=True)

    assert cleanup_observed
    assert not (tmp_path / "run.json").exists()
    assert (tmp_path / "report.xlsx").is_file()
    assert (tmp_path / REPORT_BINDING_NAME).is_file()
    assert is_valid_bound_report(tmp_path / "report.xlsx")


def test_pipeline_error_remains_primary_when_summary_publication_also_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runner_module, "write_json_atomic", _fail_run_summary)

    result = _run(tmp_path, source="not-a-source")

    _assert_failed_without_report(result)
    primary = (
        "unknown source 'not-a-source'; expected fixture, manual or ahrefs"
    )
    assert result.error == (
        f"{primary}; run.json publication failed: "
        "injected run summary publication failure"
    )
    assert not (tmp_path / "run.json").exists()
    assert not (tmp_path / "report.xlsx").exists()
    assert not (tmp_path / REPORT_BINDING_NAME).exists()
