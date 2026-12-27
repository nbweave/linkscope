# -*- coding: utf-8 -*-
"""DR-02-R1: the durable unbound interval owes a checkpoint, not free trust.

An explicitly authorized partial rerun (``--force-from`` stopping before the
report stage) durably unbinds the report and deletes its marker. That is a
legitimate, resumable state. But before this fix, a later *ordinary*
(non-forced) invocation would rebuild and re-bind the report from whatever
bytes happened to sit in the six upstream JSON files at that moment, with no
comparison to what the authorized rerun actually produced. Anything with
filesystem access to the outdir during that open window -- a bug, a stray
process, an actor with no force authority -- could silently have its bytes
adopted, including files entirely outside the authorized rerun's own scope.

The fix seals a checkpoint of the exact upstream bytes a completed, clean
partial rerun leaves behind, atomically alongside the unbind, and requires a
later ordinary resume to match it exactly before it may rebuild the report.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Iterator

import pytest

from linkscope.pipeline.deadline import DeadlineExceeded, RunDeadline
from linkscope.pipeline.manifest import (
    MANIFEST_NAME,
    REPORT_BINDING_CHECKPOINT_KEY,
    REPORT_BINDING_LIFECYCLE_KEY,
)
from linkscope.pipeline.report_binding import (
    REPORT_BINDING_NAME,
    REPORT_NAME,
    UPSTREAM_JSON_NAMES,
    is_valid_bound_report,
)
from linkscope.pipeline.runner import PipelineResult, run_pipeline
from linkscope.pipeline.status import ResultStatus
from linkscope.sources.fixture import FixtureSource
from tests.offline_ahrefs import block_sockets
from tests.test_pipeline import CLIENT, RIVALS3, _settings

pytestmark = pytest.mark.e2e

FORCE_REQUIRED = "--force-from or a new outdir"


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    with block_sockets():
        yield


def _pipeline(outdir: Path, **kwargs: Any) -> PipelineResult:
    return run_pipeline(
        CLIENT,
        list(RIVALS3),
        _settings(),
        outdir=outdir,
        source=FixtureSource(),
        **kwargs,
    )


def _load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _write(path: Path, value: Any) -> None:
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _lifecycle(outdir: Path) -> dict[str, Any] | None:
    return _load(outdir / MANIFEST_NAME).get(REPORT_BINDING_LIFECYCLE_KEY)


def _checkpoint(outdir: Path) -> dict[str, Any] | None:
    return _load(outdir / MANIFEST_NAME).get(REPORT_BINDING_CHECKPOINT_KEY)


def _tamper(outdir: Path, name: str) -> None:
    """Change a business value in one upstream file while staying stage-valid."""
    path = outdir / name
    document = _load(path)
    document["_dr02r1_tamper"] = "unauthorized-out-of-band-write"
    _write(path, document)


def _seed_and_partial_rerun(tmp_path: Path) -> tuple[Path, Path]:
    """Seed a bound run, then an authorized partial rerun that stops early."""
    seeded = _pipeline(tmp_path)
    assert seeded.status is not ResultStatus.FAILED, seeded.error
    report = tmp_path / REPORT_NAME
    marker = tmp_path / REPORT_BINDING_NAME
    assert is_valid_bound_report(report)
    assert _lifecycle(tmp_path)["state"] == "required"
    assert _checkpoint(tmp_path) is not None
    assert _checkpoint(tmp_path)["sealed"] == "fresh"

    partial = _pipeline(tmp_path, force_from="forecast", stop_after="plan")
    assert partial.status is not ResultStatus.FAILED, partial.error
    assert partial.ran == ("forecast", "plan")
    assert not marker.exists()
    assert _lifecycle(tmp_path)["state"] == "unbound"
    checkpoint = _checkpoint(tmp_path)
    assert checkpoint is not None
    assert checkpoint["sealed"] is True
    assert set(checkpoint["upstream_sha256"]) == set(UPSTREAM_JSON_NAMES)
    return report, marker


def test_untampered_partial_rerun_still_completes_on_ordinary_resume(
    tmp_path: Path,
) -> None:
    """The legitimate workflow this fix must not break."""
    report, marker = _seed_and_partial_rerun(tmp_path)

    completed = _pipeline(tmp_path)

    assert completed.status is not ResultStatus.FAILED, completed.error
    assert completed.ran == ("report",)
    assert is_valid_bound_report(report)
    assert _lifecycle(tmp_path)["state"] == "required"
    assert marker.is_file()


@pytest.mark.parametrize(
    "name",
    UPSTREAM_JSON_NAMES,
    ids=lambda item: item.replace(".json", ""),
)
def test_tamper_after_authorized_rerun_fails_closed_on_ordinary_resume(
    tmp_path: Path,
    name: str,
) -> None:
    """DR-02-R1 counterexample: post-authorization tamper must not be adopted.

    ``forecast.json`` and ``plan.json`` are inside the force_from=forecast
    scope; the remaining four files are outside it. All six must be refused
    identically: the checkpoint covers all six upstream files, not just the ones
    the rerun touched.
    """
    report, marker = _seed_and_partial_rerun(tmp_path)
    report_before = report.read_bytes()

    _tamper(tmp_path, name)
    tampered_bytes = (tmp_path / name).read_bytes()

    result = _pipeline(tmp_path)

    assert result.status is ResultStatus.FAILED
    assert result.ran == ()
    assert FORCE_REQUIRED in (result.error or "")
    assert not marker.exists()
    assert report.read_bytes() == report_before
    assert (tmp_path / name).read_bytes() == tampered_bytes
    assert _lifecycle(tmp_path)["state"] == "unbound"

    # Explicit force remains the recovery authority.
    recovered = _pipeline(tmp_path, force_from="forecast")
    assert recovered.status is not ResultStatus.FAILED, recovered.error
    assert is_valid_bound_report(report)
    assert _lifecycle(tmp_path)["state"] == "required"


def test_crash_before_checkpoint_seals_fails_closed(tmp_path: Path) -> None:
    """A crash between unbind and seal must grant no more authority than that.

    Simulated by unbinding (as the real partial-rerun invocation does) but
    never sealing -- exactly what a crash immediately after unbind, or mid
    forced-stage-rerun, durably leaves behind.
    """
    from linkscope.pipeline import report_binding

    seeded = _pipeline(tmp_path)
    assert seeded.status is not ResultStatus.FAILED, seeded.error
    report = tmp_path / REPORT_NAME
    marker = tmp_path / REPORT_BINDING_NAME

    report_binding.invalidate_report_binding(report, allow_rebind=True)
    assert not marker.exists()
    assert _lifecycle(tmp_path)["state"] == "unbound"
    checkpoint = _checkpoint(tmp_path)
    assert checkpoint is not None
    assert checkpoint["sealed"] is False
    assert checkpoint["upstream_sha256"] is None

    result = _pipeline(tmp_path)

    assert result.status is ResultStatus.FAILED
    assert result.ran == ()
    assert FORCE_REQUIRED in (result.error or "")
    assert _checkpoint(tmp_path)["sealed"] is False


def test_never_forced_directory_stays_fully_permissive(tmp_path: Path) -> None:
    """A plain directory that was never explicitly unbound carries fresh sentinel."""
    partial = _pipeline(tmp_path, stop_after="plan")
    assert partial.status is not ResultStatus.FAILED, partial.error
    assert _checkpoint(tmp_path) is not None
    assert _checkpoint(tmp_path)["sealed"] == "fresh"
    assert _lifecycle(tmp_path)["state"] == "unbound"

    completed = _pipeline(tmp_path)

    assert completed.status is not ResultStatus.FAILED, completed.error
    assert completed.ran == ("report",)
    assert is_valid_bound_report(tmp_path / REPORT_NAME)
    assert _checkpoint(tmp_path) is not None
    assert _checkpoint(tmp_path)["sealed"] == "fresh"


def test_deleted_checkpoint_key_after_sealed_partial_rerun_fails_closed(
    tmp_path: Path,
) -> None:
    """Deleting checkpoint key after a sealed partial rerun must fail closed."""
    report, marker = _seed_and_partial_rerun(tmp_path)
    manifest = _load(tmp_path / MANIFEST_NAME)
    assert manifest.get(REPORT_BINDING_CHECKPOINT_KEY) is not None
    manifest.pop(REPORT_BINDING_CHECKPOINT_KEY, None)
    _write(tmp_path / MANIFEST_NAME, manifest)

    result = _pipeline(tmp_path)
    assert result.status is ResultStatus.FAILED
    assert result.ran == ()
    assert FORCE_REQUIRED in (result.error or "")


def test_deleted_checkpoint_key_from_fresh_manifest_fails_closed(
    tmp_path: Path,
) -> None:
    """Deleting the fresh sentinel from a fresh progressive manifest must fail closed."""
    partial = _pipeline(tmp_path, stop_after="plan")
    assert partial.status is not ResultStatus.FAILED, partial.error
    manifest = _load(tmp_path / MANIFEST_NAME)
    assert manifest.get(REPORT_BINDING_CHECKPOINT_KEY) is not None
    assert manifest[REPORT_BINDING_CHECKPOINT_KEY]["sealed"] == "fresh"
    manifest.pop(REPORT_BINDING_CHECKPOINT_KEY, None)
    _write(tmp_path / MANIFEST_NAME, manifest)

    result = _pipeline(tmp_path)
    assert result.status is ResultStatus.FAILED
    assert result.ran == ()
    assert FORCE_REQUIRED in (result.error or "")


def test_second_authorized_rerun_reopens_its_own_checkpoint(tmp_path: Path) -> None:
    """A further --force-from grant must re-earn its own seal, not reuse the old one."""
    report, marker = _seed_and_partial_rerun(tmp_path)
    first_checkpoint = _checkpoint(tmp_path)

    second = _pipeline(tmp_path, force_from="plan", stop_after="plan")
    assert second.status is not ResultStatus.FAILED, second.error
    second_checkpoint = _checkpoint(tmp_path)
    assert second_checkpoint is not None
    assert second_checkpoint != first_checkpoint
    assert second_checkpoint["sealed"] is True

    completed = _pipeline(tmp_path)
    assert completed.status is not ResultStatus.FAILED, completed.error
    assert completed.ran == ("report",)
    assert is_valid_bound_report(report)
    assert _lifecycle(tmp_path)["state"] == "required"


def test_late_deadline_exceeded_before_finish_does_not_seal_checkpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A late deadline expiry in _finish must leave checkpoint unsealed."""
    _seed_and_partial_rerun(tmp_path)
    original_check = RunDeadline.check

    def failing_check(self: RunDeadline, point: str, *args: Any, **kwargs: Any) -> None:
        if point == "run:before-finish":
            raise DeadlineExceeded("run", point, global_expired=True)
        original_check(self, point, *args, **kwargs)

    monkeypatch.setattr(RunDeadline, "check", failing_check)

    partial = _pipeline(tmp_path, force_from="forecast", stop_after="plan")
    assert partial.status is ResultStatus.FAILED
    assert "run:before-finish" in (partial.error or "")

    chk = _checkpoint(tmp_path)
    assert chk is not None
    assert chk["sealed"] is False

    monkeypatch.undo()
    resume = _pipeline(tmp_path)
    assert resume.status is ResultStatus.FAILED
    assert FORCE_REQUIRED in (resume.error or "")


def test_late_deadline_exceeded_after_finish_write_does_not_seal_checkpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A late deadline expiry in _publish_final_summary must leave checkpoint unsealed."""
    _seed_and_partial_rerun(tmp_path)
    original_check = RunDeadline.check

    def failing_check(self: RunDeadline, point: str, *args: Any, **kwargs: Any) -> None:
        if point == "run:after-finish-write":
            raise DeadlineExceeded("run", point, global_expired=True)
        original_check(self, point, *args, **kwargs)

    monkeypatch.setattr(RunDeadline, "check", failing_check)

    partial = _pipeline(tmp_path, force_from="forecast", stop_after="plan")
    assert partial.status is ResultStatus.FAILED
    assert "run:after-finish-write" in (partial.error or "")

    chk = _checkpoint(tmp_path)
    assert chk is not None
    assert chk["sealed"] is False

    monkeypatch.undo()
    resume = _pipeline(tmp_path)
    assert resume.status is ResultStatus.FAILED
    assert FORCE_REQUIRED in (resume.error or "")


def test_summary_publication_oserror_does_not_seal_checkpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An OSError publishing run.json must leave checkpoint unsealed."""
    from linkscope.pipeline import runner

    _seed_and_partial_rerun(tmp_path)
    original_write = runner.write_json_atomic

    def failing_write(path: Path, data: Any) -> None:
        if path.name == "run.json":
            raise OSError("simulated disk write failure on run.json")
        original_write(path, data)

    monkeypatch.setattr(runner, "write_json_atomic", failing_write)

    partial = _pipeline(tmp_path, force_from="forecast", stop_after="plan")
    assert partial.status is ResultStatus.FAILED
    assert "run.json publication failed" in (partial.error or "")

    chk = _checkpoint(tmp_path)
    assert chk is not None
    assert chk["sealed"] is False

    monkeypatch.undo()
    resume = _pipeline(tmp_path)
    assert resume.status is ResultStatus.FAILED
    assert FORCE_REQUIRED in (resume.error or "")


def _corrupt_empty_dict(chk: dict[str, Any], _manifest: dict[str, Any]) -> None:
    chk.clear()


def _corrupt_string_payload(_chk: dict[str, Any], manifest: dict[str, Any]) -> None:
    manifest[REPORT_BINDING_CHECKPOINT_KEY] = "invalid-checkpoint-string"


def _corrupt_version(chk: dict[str, Any], _manifest: dict[str, Any]) -> None:
    chk["checkpoint_version"] = "9.9.9"


def _corrupt_unsealed(chk: dict[str, Any], _manifest: dict[str, Any]) -> None:
    chk["sealed"] = "true"


def _corrupt_fingerprint(chk: dict[str, Any], _manifest: dict[str, Any]) -> None:
    chk["manifest_fingerprint"] = "0" * 64


def _corrupt_run_id(chk: dict[str, Any], _manifest: dict[str, Any]) -> None:
    chk["created_by_run_id"] = "foreign-run-id"


def _corrupt_missing_upstream_entry(chk: dict[str, Any], _manifest: dict[str, Any]) -> None:
    chk["upstream_sha256"].pop("plan.json", None)


def _corrupt_invalid_upstream_digest(chk: dict[str, Any], _manifest: dict[str, Any]) -> None:
    chk["upstream_sha256"]["plan.json"] = "not-a-valid-sha256-hex"


def _corrupt_extra_key(chk: dict[str, Any], _manifest: dict[str, Any]) -> None:
    chk["unexpected_key"] = "unexpected"


@pytest.mark.parametrize(
    "corrupt",
    (
        _corrupt_empty_dict,
        _corrupt_string_payload,
        _corrupt_version,
        _corrupt_unsealed,
        _corrupt_fingerprint,
        _corrupt_run_id,
        _corrupt_missing_upstream_entry,
        _corrupt_invalid_upstream_digest,
        _corrupt_extra_key,
    ),
    ids=(
        "empty_dict",
        "string_payload",
        "wrong_version",
        "non_bool_sealed",
        "wrong_fingerprint",
        "wrong_run_id",
        "missing_upstream_entry",
        "invalid_upstream_digest",
        "extra_key",
    ),
)
def test_malformed_checkpoint_payload_fails_closed(
    tmp_path: Path,
    corrupt: Callable[[dict[str, Any], dict[str, Any]], None],
) -> None:
    """Any malformed checkpoint payload fails closed without granting authority."""
    _seed_and_partial_rerun(tmp_path)
    manifest = _load(tmp_path / MANIFEST_NAME)
    checkpoint = manifest[REPORT_BINDING_CHECKPOINT_KEY]
    corrupt(checkpoint, manifest)
    _write(tmp_path / MANIFEST_NAME, manifest)

    result = _pipeline(tmp_path)
    assert result.status is ResultStatus.FAILED
    assert FORCE_REQUIRED in (result.error or "")
